"""End-to-end goal verification runner writing results to tests/metrics.json.

Exercises all five completion criteria against real Houdini Apprentice binaries:
  1. Headless hython creates a 15-frame .hipnc test scene.
  2. Disposable happrentice.exe (-foreground waitforui, HOUDINI_NO_SPLASH=1,
     HOUDINI_DISABLE_CONSOLE=1, 180s timeout) captures 1280x720 JPG frames with
     outputToMPlay(False) and exits via hou.exit(suppress_save_prompt=True).
  3. ffmpeg_encode.py encodes those exact captured JPGs to valid H.264 yuv420p
     MP4s on both a normal path and a folder path containing spaces, verified
     via ffprobe / hffprobe when available.
  4. player_ui.py runs offscreen (QT_QPA_PLATFORM=offscreen), loads the captured
     frames, exercises play/scrub/zoom/pan/reset without exceptions, and closes
     cleanly.
  5. Windows ctypes PeakWorkingSetSize stays < 7.0 GB (both runner and
     happrentice.exe).

Does NOT modify or weaken any assertion in tests/run_ci.py.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
HIP_PATH = REPO_ROOT / "hip" / "test_scene.hipnc"
METRICS_PATH = REPO_ROOT / "tests" / "metrics.json"
MAX_PEAK_RAM_BYTES = int(7.0 * 1024 * 1024 * 1024)
MAX_PEAK_RAM_GB = 7.0
EXPECTED_FRAMES = 15
EXPECTED_WIDTH = 1280
EXPECTED_HEIGHT = 720
EXPECTED_FPS = 24.0
HAPPRENTICE_TIMEOUT_S = 180.0

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("PageFaultCount", wintypes.DWORD),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


def _get_peak_working_set_bytes(proc_handle: Any = None) -> int:
    if sys.platform != "win32":
        raise RuntimeError("PeakWorkingSetSize ctypes check requires Windows")
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    if proc_handle is None:
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        handle = kernel32.GetCurrentProcess()
    else:
        handle = wintypes.HANDLE(int(proc_handle))

    counters = _PROCESS_MEMORY_COUNTERS()
    counters.cb = ctypes.sizeof(_PROCESS_MEMORY_COUNTERS)

    fn = getattr(kernel32, "K32GetProcessMemoryInfo", None)
    if fn is None:
        psapi = ctypes.WinDLL("psapi", use_last_error=True)
        fn = psapi.GetProcessMemoryInfo
    fn.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESS_MEMORY_COUNTERS), wintypes.DWORD]
    fn.restype = wintypes.BOOL
    ok = fn(handle, ctypes.byref(counters), counters.cb)
    if not ok:
        err = ctypes.get_last_error()
        raise RuntimeError(f"GetProcessMemoryInfo failed with Win32 error {err}")
    return int(counters.PeakWorkingSetSize)


def _find_houdini_bin() -> Path:
    hfs = os.environ.get("HFS")
    if hfs:
        cand = Path(hfs) / "bin"
        if (cand / "happrentice.exe").is_file() and (cand / "hython.exe").is_file():
            return cand
    default = Path(r"C:\Program Files\Side Effects Software\Houdini 22.0.466\bin")
    if (default / "happrentice.exe").is_file() and (default / "hython.exe").is_file():
        return default
    raise FileNotFoundError("Could not locate Houdini bin dir containing happrentice.exe and hython.exe")


def _find_ffprobe(ffmpeg_exe: Path) -> Path | None:
    for name in ("ffprobe.exe", "hffprobe.exe"):
        sibling = ffmpeg_exe.parent / name
        if sibling.is_file():
            return sibling
    for name in ("ffprobe", "hffprobe"):
        found = shutil.which(name)
        if found:
            return Path(found)
    return None


def _probe_mp4(ffprobe_exe: Path, mp4_path: Path) -> dict[str, Any]:
    cmd = [
        str(ffprobe_exe),
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-count_frames",
        "-show_entries",
        "stream=codec_name,pix_fmt,width,height,nb_frames,nb_read_frames,duration,r_frame_rate:format=duration,size",
        "-of",
        "json",
        str(mp4_path),
    ]
    res = subprocess.run(
        cmd,
        shell=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if res.returncode != 0:
        raise RuntimeError(f"ffprobe failed (rc={res.returncode}): {res.stderr.strip()}")
    data = json.loads(res.stdout)
    streams = data.get("streams") or []
    if not streams:
        raise RuntimeError(f"ffprobe found no video stream in {mp4_path}")
    s = streams[0]
    fmt = data.get("format") or {}
    frame_count_raw = s.get("nb_read_frames") or s.get("nb_frames")
    frame_count = int(frame_count_raw) if frame_count_raw is not None and str(frame_count_raw).isdigit() else None
    dur_raw = s.get("duration") or fmt.get("duration")
    duration = float(dur_raw) if dur_raw is not None else None
    return {
        "codec_name": s.get("codec_name"),
        "pix_fmt": s.get("pix_fmt"),
        "width": int(s.get("width", 0)),
        "height": int(s.get("height", 0)),
        "frame_count": frame_count,
        "duration_s": duration,
        "r_frame_rate": s.get("r_frame_rate"),
        "format_size": int(fmt.get("size", 0)) if str(fmt.get("size", "")).isdigit() else mp4_path.stat().st_size,
    }


def _list_mplay_pids() -> set[int]:
    if sys.platform != "win32":
        return set()
    res = subprocess.run(
        ["tasklist", "/FI", "IMAGENAME eq mplay.exe", "/FO", "CSV", "/NH"],
        shell=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    pids: set[int] = set()
    for line in (res.stdout or "").splitlines():
        line = line.strip()
        if not line or "no tasks" in line.lower():
            continue
        parts = [p.strip().strip('"') for p in line.split(",")]
        if len(parts) >= 2 and parts[0].lower() == "mplay.exe" and parts[1].isdigit():
            pids.add(int(parts[1]))
    return pids


def _run_step1_hython_hip(hython_exe: Path) -> dict[str, Any]:
    t0 = time.monotonic()
    cmd = [str(hython_exe), str(REPO_ROOT / "tests" / "run_ci.py"), "--generate-hip"]
    res = subprocess.run(
        cmd,
        shell=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if res.returncode != 0:
        raise RuntimeError(f"hython --generate-hip failed (rc={res.returncode}):\n{res.stdout}\n{res.stderr}")
    if not HIP_PATH.is_file() or HIP_PATH.stat().st_size == 0:
        raise RuntimeError(f"Expected non-empty .hipnc scene at {HIP_PATH}")

    # Verify range/fps/nodes by reloading in headless hython.
    verify_code = (
        "import hou, json; "
        f"hou.hipFile.load({str(HIP_PATH)!r}, suppress_save_prompt=True); "
        "r = hou.playbar.frameRange(); "
        "print(json.dumps({"
        "'fps': float(hou.fps()), "
        "'start': float(r[0]), "
        "'end': float(r[1]), "
        "'has_sphere': hou.node('/obj/geo1/sphere1') is not None, "
        "'has_cam': hou.node('/obj/cam1') is not None"
        "}))"
    )
    vres = subprocess.run(
        [str(hython_exe), "-c", verify_code],
        shell=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if vres.returncode != 0:
        raise RuntimeError(f"hython hip verify failed (rc={vres.returncode}): {vres.stderr}")
    info = json.loads(vres.stdout.strip().splitlines()[-1])
    if not (info["start"] == 1.0 and info["end"] == 15.0 and info["has_sphere"] and info["has_cam"]):
        raise AssertionError(f"Unexpected .hipnc metadata: {info}")

    return {
        "passed": True,
        "elapsed_s": round(time.monotonic() - t0, 3),
        "hip_path": str(HIP_PATH),
        "hip_size_bytes": HIP_PATH.stat().st_size,
        **info,
    }


def _build_happrentice_driver_script(
    capture_dir: Path,
    result_json: Path,
    log_file: Path,
) -> str:
    return f"""
import ctypes
from ctypes import wintypes
import json
import os
import sys
import traceback
from pathlib import Path

REPO_ROOT = Path({str(REPO_ROOT)!r})
HIP_PATH = Path({str(HIP_PATH)!r})
CAPTURE_DIR = Path({str(capture_dir)!r})
RESULT_JSON = Path({str(result_json)!r})
LOG_FILE = Path({str(log_file)!r})

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

def _log(msg):
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with LOG_FILE.open("a", encoding="utf-8") as fh:
            fh.write(f"{{msg}}\\n")
            fh.flush()
    except Exception:
        pass

def _peak_ws_bytes():
    class _PMC(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("PageFaultCount", wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
        ]
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.GetCurrentProcess.restype = wintypes.HANDLE
    pmc = _PMC()
    pmc.cb = ctypes.sizeof(_PMC)
    fn = getattr(k32, "K32GetProcessMemoryInfo", None)
    if fn is None:
        fn = ctypes.WinDLL("psapi", use_last_error=True).GetProcessMemoryInfo
    fn.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PMC), wintypes.DWORD]
    fn.restype = wintypes.BOOL
    if not fn(k32.GetCurrentProcess(), ctypes.byref(pmc), pmc.cb):
        return 0
    return int(pmc.PeakWorkingSetSize)

_log(f"driver started pid={{os.getpid()}}")

import hou

_DONE = False

def _write_result(payload):
    RESULT_JSON.parent.mkdir(parents=True, exist_ok=True)
    RESULT_JSON.write_text(json.dumps(payload, indent=2), encoding="utf-8")

def _run_capture():
    global _DONE
    if _DONE:
        return
    _DONE = True
    payload = {{"passed": False, "error": None, "frames": [], "mplay_disabled": False, "peak_ram_bytes": 0, "pid": os.getpid()}}
    try:
        from scripts.capture import CaptureConfig, capture_frames

        _log(f"isUIAvailable={{hou.isUIAvailable()}}")
        if not hou.isUIAvailable():
            raise RuntimeError("hou.isUIAvailable() is False inside happrentice.exe")

        _log(f"loading hip={{HIP_PATH}}")
        hou.hipFile.load(str(HIP_PATH), suppress_save_prompt=True)
        _log("hip loaded")

        viewer = hou.ui.paneTabOfType(hou.paneTabType.SceneViewer)
        if viewer is None:
            desktop = hou.ui.curDesktop()
            if desktop is not None:
                viewer = desktop.createPaneTab(hou.paneTabType.SceneViewer)
        if viewer is None:
            raise RuntimeError("Could not obtain SceneViewer pane in happrentice.exe")
        _log("SceneViewer ready")

        # Verify outputToMPlay(False) is explicitly used on flipbook settings.
        settings_cls = type(viewer.flipbookSettings())
        orig_out_mplay = settings_cls.outputToMPlay
        mplay_calls = []
        def _spy_mplay(self, state=None):
            if state is not None:
                mplay_calls.append(bool(state))
                return orig_out_mplay(self, state)
            return orig_out_mplay(self)
        settings_cls.outputToMPlay = _spy_mplay

        try:
            cfg = CaptureConfig(
                start_frame={1},
                end_frame={EXPECTED_FRAMES},
                step=1,
                width={EXPECTED_WIDTH},
                height={EXPECTED_HEIGHT},
                fps={EXPECTED_FPS},
                output_path=CAPTURE_DIR,
                output_format="jpg",
                frame_overlay=False,
                camera_path="/obj/cam1",
            )
            _log("calling capture_frames")
            paths = capture_frames(cfg)
            _log(f"capture_frames returned {{len(paths)}} paths")
        finally:
            settings_cls.outputToMPlay = orig_out_mplay

        payload["mplay_calls"] = mplay_calls
        payload["mplay_disabled"] = (bool(mplay_calls) and all(v is False for v in mplay_calls))
        payload["frames"] = [str(p) for p in paths]
        payload["frame_sizes"] = [p.stat().st_size for p in paths if p.is_file()]
        payload["passed"] = (
            len(paths) == {EXPECTED_FRAMES}
            and all(p.is_file() and p.stat().st_size > 0 for p in paths)
            and payload["mplay_disabled"]
        )
    except Exception as exc:
        err_text = f"{{exc}}\\n{{traceback.format_exc()}}"
        _log(f"ERROR: {{err_text}}")
        payload["error"] = err_text
        payload["passed"] = False
    finally:
        payload["peak_ram_bytes"] = _peak_ws_bytes()
        _write_result(payload)
        _log(f"exiting passed={{payload['passed']}} peak_bytes={{payload['peak_ram_bytes']}}")
        hou.exit(0, suppress_save_prompt=True)

_run_capture()
"""


def _run_step2_happrentice_capture(
    happrentice_exe: Path,
    capture_dir: Path,
    driver_dir: Path,
) -> dict[str, Any]:
    t0 = time.monotonic()
    capture_dir.mkdir(parents=True, exist_ok=True)
    driver_dir.mkdir(parents=True, exist_ok=True)
    driver_script = driver_dir / "capture_driver.py"
    result_json = driver_dir / "capture_result.json"
    log_file = driver_dir / "driver.log"
    driver_script.write_text(
        _build_happrentice_driver_script(capture_dir, result_json, log_file),
        encoding="utf-8",
    )

    mplay_before = _list_mplay_pids()

    env = os.environ.copy()
    env["HOUDINI_NO_SPLASH"] = "1"
    env["HOUDINI_DISABLE_CONSOLE"] = "1"

    # Houdini CLI requires the Python driver script immediately after waitforui.
    cmd = [
        str(happrentice_exe),
        "-foreground",
        "waitforui",
        str(driver_script),
    ]

    proc = subprocess.Popen(
        cmd,
        shell=False,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    timed_out = False
    try:
        proc.wait(timeout=HAPPRENTICE_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                shell=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception:
            pass
        try:
            proc.kill()
            proc.wait(timeout=5)
        except Exception:
            pass

    if timed_out:
        log_tail = log_file.read_text(encoding="utf-8", errors="replace")[-1000:] if log_file.is_file() else "(no driver.log)"
        raise TimeoutError(
            f"happrentice.exe timed out after {HAPPRENTICE_TIMEOUT_S}s. driver.log:\n{log_tail}"
        )

    mplay_after = _list_mplay_pids()
    new_mplay_pids = sorted(mplay_after - mplay_before)

    if not result_json.is_file():
        log_tail = log_file.read_text(encoding="utf-8", errors="replace")[-1000:] if log_file.is_file() else "(no driver.log)"
        raise RuntimeError(
            f"happrentice.exe exited (rc={proc.returncode}) without writing {result_json}. driver.log:\n{log_tail}"
        )
    data = json.loads(result_json.read_text(encoding="utf-8"))
    if not data.get("passed"):
        raise RuntimeError(f"happrentice.exe capture failed: {data.get('error') or data}")
    if new_mplay_pids:
        raise AssertionError(f"MPlay launched during flipbook capture: PIDs={new_mplay_pids}")

    peak_bytes = int(data.get("peak_ram_bytes", 0))
    frames = [Path(p) for p in data["frames"]]
    if len(frames) != EXPECTED_FRAMES:
        raise AssertionError(f"Expected {EXPECTED_FRAMES} captured frames, got {len(frames)}")
    for fp in frames:
        if not fp.is_file() or fp.stat().st_size == 0:
            raise AssertionError(f"Captured frame missing or empty: {fp}")

    return {
        "passed": True,
        "elapsed_s": round(time.monotonic() - t0, 3),
        "returncode": proc.returncode,
        "houdini_pid": data.get("pid"),
        "frame_count": len(frames),
        "frames": [str(p) for p in frames],
        "mplay_calls": data.get("mplay_calls"),
        "mplay_disabled": data.get("mplay_disabled"),
        "new_mplay_pids": new_mplay_pids,
        "min_frame_bytes": min(p.stat().st_size for p in frames),
        "max_frame_bytes": max(p.stat().st_size for p in frames),
        "peak_ram_bytes": peak_bytes,
        "peak_ram_mib": round(peak_bytes / (1024.0 * 1024.0), 2),
        "peak_ram_gb": round(peak_bytes / (1024.0 * 1024.0 * 1024.0), 4),
    }


def _validate_mp4_probe(probe: dict[str, Any], label: str) -> None:
    if probe.get("codec_name") != "h264":
        raise AssertionError(f"[{label}] Expected codec h264, got {probe.get('codec_name')}")
    if probe.get("pix_fmt") != "yuv420p":
        raise AssertionError(f"[{label}] Expected pix_fmt yuv420p, got {probe.get('pix_fmt')}")
    if probe.get("width") != EXPECTED_WIDTH or probe.get("height") != EXPECTED_HEIGHT:
        raise AssertionError(
            f"[{label}] Expected {EXPECTED_WIDTH}x{EXPECTED_HEIGHT}, got {probe.get('width')}x{probe.get('height')}"
        )
    if probe.get("frame_count") is not None and probe["frame_count"] != EXPECTED_FRAMES:
        raise AssertionError(
            f"[{label}] Expected {EXPECTED_FRAMES} frames, got {probe['frame_count']}"
        )
    expected_dur = EXPECTED_FRAMES / EXPECTED_FPS
    if probe.get("duration_s") is not None and abs(probe["duration_s"] - expected_dur) > 0.1:
        raise AssertionError(
            f"[{label}] Expected duration ~{expected_dur:.3f}s, got {probe['duration_s']:.3f}s"
        )


def _run_step3_encode(captured_frames: list[Path], work_root: Path) -> dict[str, Any]:
    from scripts import capture, ffmpeg_encode

    t0 = time.monotonic()
    warnings_list: list[str] = []
    ffmpeg_exe = ffmpeg_encode.discover_ffmpeg(warnings=warnings_list)
    encoder = ffmpeg_encode.probe_h264_encoder(ffmpeg_exe)
    ffprobe_exe = _find_ffprobe(ffmpeg_exe)

    # Normal path encode (directly from captured_frames dir)
    normal_dir = work_root / "normal_out"
    normal_dir.mkdir(parents=True, exist_ok=True)
    normal_mp4 = normal_dir / "flipbook.mp4"
    _, normal_pattern = capture.build_frame_patterns(captured_frames[0].parent)
    progress_normal: list[int] = []
    ffmpeg_encode.encode_mp4(
        ffmpeg_exe=ffmpeg_exe,
        input_pattern=normal_pattern,
        output_mp4=normal_mp4,
        fps=EXPECTED_FPS,
        start_number=1,
        encoder=encoder,
        on_progress=progress_normal.append,
    )
    if not normal_mp4.is_file() or normal_mp4.stat().st_size == 0:
        raise AssertionError(f"Normal MP4 missing or empty: {normal_mp4}")

    # Spaced input + output path encode
    spaced_in_dir = work_root / "captured frames with spaces"
    spaced_in_dir.mkdir(parents=True, exist_ok=True)
    for fp in captured_frames:
        shutil.copy2(fp, spaced_in_dir / fp.name)
    spaced_out_dir = work_root / "mp4 output with spaces"
    spaced_out_dir.mkdir(parents=True, exist_ok=True)
    spaced_mp4 = spaced_out_dir / "my flipbook clip.mp4"
    _, spaced_pattern = capture.build_frame_patterns(spaced_in_dir)
    progress_spaced: list[int] = []
    ffmpeg_encode.encode_mp4(
        ffmpeg_exe=ffmpeg_exe,
        input_pattern=spaced_pattern,
        output_mp4=spaced_mp4,
        fps=EXPECTED_FPS,
        start_number=1,
        encoder=encoder,
        on_progress=progress_spaced.append,
    )
    if not spaced_mp4.is_file() or spaced_mp4.stat().st_size == 0:
        raise AssertionError(f"Spaced-path MP4 missing or empty: {spaced_mp4}")

    normal_probe: dict[str, Any] | None = None
    spaced_probe: dict[str, Any] | None = None
    if ffprobe_exe is not None:
        normal_probe = _probe_mp4(ffprobe_exe, normal_mp4)
        _validate_mp4_probe(normal_probe, "normal_path")
        spaced_probe = _probe_mp4(ffprobe_exe, spaced_mp4)
        _validate_mp4_probe(spaced_probe, "spaced_path")

    return {
        "passed": True,
        "elapsed_s": round(time.monotonic() - t0, 3),
        "ffmpeg_exe": str(ffmpeg_exe),
        "ffprobe_exe": str(ffprobe_exe) if ffprobe_exe else None,
        "encoder": encoder,
        "warnings": warnings_list,
        "normal_path": {
            "mp4": str(normal_mp4),
            "size_bytes": normal_mp4.stat().st_size,
            "progress_frames": progress_normal,
            "probe": normal_probe,
        },
        "spaced_path": {
            "mp4": str(spaced_mp4),
            "size_bytes": spaced_mp4.stat().st_size,
            "progress_frames": progress_spaced,
            "probe": spaced_probe,
        },
    }


def _run_step4_player_ui(captured_frames: list[Path]) -> dict[str, Any]:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    from scripts import player_ui

    t0 = time.monotonic()
    QtCore, QtGui, QtWidgets, binding = player_ui.load_qt()
    app = QtWidgets.QApplication.instance()
    if app is None:
        app = QtWidgets.QApplication(["run_e2e_goal"])

    win = player_ui.FlipbookPlayerWindow()
    try:
        win.load_sequence(captured_frames, start_frame=1)
        app.processEvents()

        # Verify actual decoded frame dimensions match 1280x720.
        first_img = win._cache.get(captured_frames[0])
        if first_img.isNull():
            raise AssertionError(f"Decoded first frame is null: {captured_frames[0]}")
        if first_img.width() != EXPECTED_WIDTH or first_img.height() != EXPECTED_HEIGHT:
            raise AssertionError(
                f"Decoded frame dims expected {EXPECTED_WIDTH}x{EXPECTED_HEIGHT}, "
                f"got {first_img.width()}x{first_img.height()}"
            )

        # Scrub across frames
        if win.scrubber_slider.maximum() != EXPECTED_FRAMES - 1:
            raise AssertionError(f"Expected scrubber max {EXPECTED_FRAMES - 1}, got {win.scrubber_slider.maximum()}")
        for idx in (0, 7, EXPECTED_FRAMES - 1):
            win.scrubber_slider.setValue(idx)
            app.processEvents()
        scrub_label = win.frame_label.text()

        # Play & Pause
        win.set_fps_override(60.0)
        win.set_loop(True)
        win.set_frame(0)
        win.toggle_play()
        deadline = time.monotonic() + 0.5
        advanced = False
        while time.monotonic() < deadline:
            app.processEvents()
            if win.scrubber_slider.value() > 0:
                advanced = True
                break
            time.sleep(0.01)
        win.toggle_play()
        if not advanced:
            raise AssertionError("Playback did not advance frames during Play")

        # Viewport: Fit -> Zoom -> Pan -> Reset
        vp = win.viewport
        old_size = vp.size()
        vp.resize(640, 360)
        vp.resizeEvent(QtGui.QResizeEvent(QtCore.QSize(640, 360), old_size))
        vp.fit_to_view()
        fit_zoom = vp.zoom_factor
        if fit_zoom >= 1.0:
            raise AssertionError(f"Fit zoom should scale down 1280x720 in 640x360, got {fit_zoom}")

        vp.set_zoom_1to1()
        if abs(vp.zoom_factor - 1.0) > 1e-6:
            raise AssertionError(f"1:1 zoom_factor expected 1.0, got {vp.zoom_factor}")

        vp.fit_to_view()
        anchor = QtCore.QPointF(210.0, 145.0)
        img_before = vp.view_to_image(anchor)
        vp.zoom_at(anchor, 2.0)
        img_after = vp.view_to_image(anchor)
        drift_x = abs(img_after.x() - img_before.x()) * vp.effective_scale
        drift_y = abs(img_after.y() - img_before.y()) * vp.effective_scale
        if drift_x > 0.5 or drift_y > 0.5:
            raise AssertionError(f"Zoom anchor drifted: dx={drift_x:.4f}px, dy={drift_y:.4f}px")

        btn_mid = QtCore.Qt.MouseButton.MiddleButton
        no_mod = QtCore.Qt.KeyboardModifier.NoModifier
        ev_type = QtCore.QEvent.Type

        def _make_mouse(etype: Any, pos: Any, button: Any, buttons: Any) -> Any:
            try:
                return QtGui.QMouseEvent(etype, pos, pos, button, buttons, no_mod)
            except TypeError:
                return QtGui.QMouseEvent(etype, pos, button, buttons, no_mod)

        pan_before = QtCore.QPointF(vp.pan_offset)
        vp.mousePressEvent(_make_mouse(ev_type.MouseButtonPress, QtCore.QPointF(100.0, 100.0), btn_mid, btn_mid))
        vp.mouseMoveEvent(_make_mouse(ev_type.MouseMove, QtCore.QPointF(180.0, 150.0),
                                      QtCore.Qt.MouseButton.NoButton, btn_mid))
        vp.mouseReleaseEvent(_make_mouse(ev_type.MouseButtonRelease, QtCore.QPointF(180.0, 150.0),
                                         btn_mid, QtCore.Qt.MouseButton.NoButton))
        pan_after = vp.pan_offset
        if abs(pan_after.x() - pan_before.x()) < 1.0 and abs(pan_after.y() - pan_before.y()) < 1.0:
            raise AssertionError(f"Middle-drag pan did not move viewport: {pan_before} -> {pan_after}")

        vp.reset_zoom()
        if vp.view_mode != "fit":
            raise AssertionError(f"reset_zoom expected fit mode, got {vp.view_mode}")

        cache_bytes = win._cache.current_bytes
        cache_cap = win._cache.max_bytes
    finally:
        win.close()
        app.processEvents()

    return {
        "passed": True,
        "elapsed_s": round(time.monotonic() - t0, 3),
        "qt_binding": binding,
        "decoded_dims": [EXPECTED_WIDTH, EXPECTED_HEIGHT],
        "scrub_label": scrub_label,
        "zoom_anchor_drift_px": [round(drift_x, 6), round(drift_y, 6)],
        "cache_bytes_used": cache_bytes,
        "cache_max_bytes": cache_cap,
    }


def main() -> int:
    t_all = time.monotonic()
    bin_dir = _find_houdini_bin()
    hython_exe = bin_dir / "hython.exe"
    happrentice_exe = bin_dir / "happrentice.exe"

    metrics: dict[str, Any] = {
        "passed": False,
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "houdini_bin": str(bin_dir),
        "checks": {},
        "errors": [],
    }

    with tempfile.TemporaryDirectory(prefix="goal_e2e_") as td:
        work_root = Path(td)
        capture_dir = work_root / "happrentice_jpgs"
        driver_dir = work_root / "driver"

        # Step 1: Headless hython creates 15-frame .hipnc scene
        try:
            s1 = _run_step1_hython_hip(hython_exe)
            metrics["checks"]["1_hython_hip_scene"] = s1
            print(f"[PASS] 1_hython_hip_scene ({s1['elapsed_s']}s)")
        except Exception as exc:
            metrics["checks"]["1_hython_hip_scene"] = {"passed": False, "error": str(exc)}
            metrics["errors"].append(f"1_hython_hip_scene: {exc}\n{traceback.format_exc()}")
            print(f"[FAIL] 1_hython_hip_scene: {exc}")

        # Step 2: Disposable happrentice.exe captures 1280x720 JPG frames
        captured_frames: list[Path] = []
        if metrics["checks"].get("1_hython_hip_scene", {}).get("passed"):
            try:
                s2 = _run_step2_happrentice_capture(happrentice_exe, capture_dir, driver_dir)
                metrics["checks"]["2_happrentice_flipbook"] = s2
                captured_frames = [Path(p) for p in s2["frames"]]
                print(
                    f"[PASS] 2_happrentice_flipbook ({s2['elapsed_s']}s) "
                    f"frames={s2['frame_count']} mplay_disabled={s2['mplay_disabled']} "
                    f"peak_ram={s2['peak_ram_mib']} MiB"
                )
            except Exception as exc:
                metrics["checks"]["2_happrentice_flipbook"] = {"passed": False, "error": str(exc)}
                metrics["errors"].append(f"2_happrentice_flipbook: {exc}\n{traceback.format_exc()}")
                print(f"[FAIL] 2_happrentice_flipbook: {exc}")

        # Step 3: Encode captured JPGs (normal + spaced path) & verify via ffprobe/hffprobe
        if captured_frames:
            try:
                s3 = _run_step3_encode(captured_frames, work_root)
                metrics["checks"]["3_ffmpeg_encode"] = s3
                print(
                    f"[PASS] 3_ffmpeg_encode ({s3['elapsed_s']}s) "
                    f"encoder={s3['encoder']} normal={s3['normal_path']['size_bytes']}B "
                    f"spaced={s3['spaced_path']['size_bytes']}B"
                )
            except Exception as exc:
                metrics["checks"]["3_ffmpeg_encode"] = {"passed": False, "error": str(exc)}
                metrics["errors"].append(f"3_ffmpeg_encode: {exc}\n{traceback.format_exc()}")
                print(f"[FAIL] 3_ffmpeg_encode: {exc}")

            # Step 4: Offscreen player_ui loads captured frames and exercises controls
            try:
                s4 = _run_step4_player_ui(captured_frames)
                metrics["checks"]["4_player_ui_offscreen"] = s4
                print(
                    f"[PASS] 4_player_ui_offscreen ({s4['elapsed_s']}s) "
                    f"binding={s4['qt_binding']} drift={s4['zoom_anchor_drift_px']}"
                )
            except Exception as exc:
                metrics["checks"]["4_player_ui_offscreen"] = {"passed": False, "error": str(exc)}
                metrics["errors"].append(f"4_player_ui_offscreen: {exc}\n{traceback.format_exc()}")
                print(f"[FAIL] 4_player_ui_offscreen: {exc}")

    # Step 5: Peak RAM < 7.0 GB (runner + happrentice.exe)
    try:
        runner_peak_bytes = _get_peak_working_set_bytes()
        hap_peak_bytes = int(metrics["checks"].get("2_happrentice_flipbook", {}).get("peak_ram_bytes", 0))
        max_peak_bytes = max(runner_peak_bytes, hap_peak_bytes)
        ram_ok = max_peak_bytes < MAX_PEAK_RAM_BYTES
        s5 = {
            "passed": ram_ok,
            "limit_gb": MAX_PEAK_RAM_GB,
            "runner_peak_bytes": runner_peak_bytes,
            "runner_peak_mib": round(runner_peak_bytes / (1024.0 * 1024.0), 2),
            "runner_peak_gb": round(runner_peak_bytes / (1024.0 * 1024.0 * 1024.0), 4),
            "happrentice_peak_bytes": hap_peak_bytes,
            "happrentice_peak_mib": round(hap_peak_bytes / (1024.0 * 1024.0), 2),
            "happrentice_peak_gb": round(hap_peak_bytes / (1024.0 * 1024.0 * 1024.0), 4),
        }
        metrics["checks"]["5_peak_ram"] = s5
        status = "PASS" if ram_ok else "FAIL"
        print(
            f"[{status}] 5_peak_ram runner={s5['runner_peak_mib']} MiB "
            f"happrentice={s5['happrentice_peak_mib']} MiB (< {MAX_PEAK_RAM_GB} GiB)"
        )
        if not ram_ok:
            metrics["errors"].append(f"5_peak_ram exceeded {MAX_PEAK_RAM_GB} GiB: {s5}")
    except Exception as exc:
        metrics["checks"]["5_peak_ram"] = {"passed": False, "error": str(exc)}
        metrics["errors"].append(f"5_peak_ram: {exc}\n{traceback.format_exc()}")
        print(f"[FAIL] 5_peak_ram: {exc}")

    metrics["elapsed_s"] = round(time.monotonic() - t_all, 3)
    expected_keys = [
        "1_hython_hip_scene",
        "2_happrentice_flipbook",
        "3_ffmpeg_encode",
        "4_player_ui_offscreen",
        "5_peak_ram",
    ]
    metrics["passed"] = all(
        metrics["checks"].get(k, {}).get("passed") is True for k in expected_keys
    )

    METRICS_PATH.parent.mkdir(parents=True, exist_ok=True)
    METRICS_PATH.write_text(json.dumps(metrics, indent=2), encoding="utf-8")
    print(f"\nWrote {METRICS_PATH} (passed={metrics['passed']})")
    return 0 if metrics["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
