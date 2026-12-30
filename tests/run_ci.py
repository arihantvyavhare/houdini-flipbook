"""Stdlib CI runner for the Houdini Flipbook + FFmpeg tool.

Works identically under standard Python and Houdini's ``hython.exe``:
  - ``python tests/run_ci.py --skip-hython``
  - ``"C:\\Program Files\\Side Effects Software\\Houdini 22.0.466\\bin\\hython.exe" tests/run_ci.py``

Stages:
  a. unit         - capture, ffmpeg_encode, install_shelf unit tests
  b. hython       - .hipnc generation + headless Houdini verification
  c. offscreen_qt - QT_QPA_PLATFORM=offscreen UI, viewport, playback, cache, cancel tests
  d. encode_e2e   - odd-dim JPG sequence in path with spaces -> MP4 + mid-encode cancel
  e. peak_ram     - Windows ctypes PeakWorkingSetSize < 7.0 GiB
"""

from __future__ import annotations

import argparse
import ast
import ctypes
import glob
import math
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import warnings
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from unittest import mock
from xml.etree import ElementTree as ET

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
HIP_DIR = REPO_ROOT / "hip"
DEFAULT_HIP_PATH = HIP_DIR / "test_scene.hipnc"
MAX_PEAK_RAM_BYTES = int(7.0 * 1024 * 1024 * 1024)

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


@dataclass
class StageResult:
    name: str
    status: str  # "PASS" | "FAIL" | "SKIP"
    elapsed_s: float
    detail: str = ""


class SkipStage(RuntimeError):
    """Raised internally to mark a stage as SKIP with a reason."""


def _import_hou() -> Any | None:
    try:
        import hou  # type: ignore[import-not-found]
    except Exception:
        return None
    return hou


def _find_hython_exe() -> Path | None:
    env_override = os.environ.get("HOUDINI_HYTHON")
    if env_override:
        p = Path(env_override)
        if p.is_file():
            return p

    hfs = os.environ.get("HFS")
    if hfs:
        p = Path(hfs) / "bin" / "hython.exe"
        if p.is_file():
            return p

    preferred = Path(r"C:\Program Files\Side Effects Software\Houdini 22.0.466\bin\hython.exe")
    if preferred.is_file():
        return preferred

    matches = sorted(
        glob.glob(r"C:\Program Files\Side Effects Software\Houdini*\bin\hython.exe"),
        reverse=True,
    )
    if matches:
        return Path(matches[0])
    return None


def _get_peak_working_set_bytes() -> int:
    """Measure process peak working set on Windows via ctypes."""
    if sys.platform != "win32":
        raise SkipStage("Peak RAM ctypes check is Windows-only")

    class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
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

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    handle = kernel32.GetCurrentProcess()

    counters = PROCESS_MEMORY_COUNTERS()
    counters.cb = ctypes.sizeof(PROCESS_MEMORY_COUNTERS)

    fn = getattr(kernel32, "K32GetProcessMemoryInfo", None)
    if fn is None:
        psapi = ctypes.WinDLL("psapi", use_last_error=True)
        fn = psapi.GetProcessMemoryInfo

    fn.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESS_MEMORY_COUNTERS), wintypes.DWORD]
    fn.restype = wintypes.BOOL
    ok = fn(handle, ctypes.byref(counters), counters.cb)
    if not ok:
        err = ctypes.get_last_error()
        raise RuntimeError(f"GetProcessMemoryInfo failed with Win32 error {err}")
    return int(counters.PeakWorkingSetSize)


_DLL_DIR_HANDLES: list[Any] = []


def _ensure_qt_app() -> tuple[Any, Any, Any, str, Any]:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    if sys.platform == "win32" and hasattr(os, "add_dll_directory"):
        hfs = os.environ.get("HFS")
        if hfs:
            hfs_bin = Path(hfs) / "bin"
            if hfs_bin.is_dir():
                _DLL_DIR_HANDLES.append(os.add_dll_directory(str(hfs_bin)))
            qt_plugins = Path(hfs) / "qt" / "plugins"
            if qt_plugins.is_dir():
                os.environ.setdefault("QT_PLUGIN_PATH", str(qt_plugins))
    from scripts import player_ui

    QtCore, QtGui, QtWidgets, binding = player_ui.load_qt()
    app = QtWidgets.QApplication.instance()
    if app is None:
        app = QtWidgets.QApplication(["run_ci"])
    return QtCore, QtGui, QtWidgets, binding, app


def _write_synthetic_jpg_frames(
    output_dir: Path,
    count: int,
    width: int,
    height: int,
    start_frame: int = 1,
    stem: str = "frame",
    ffmpeg_exe: Path | None = None,
) -> list[Path]:
    """Generate synthetic JPG frames using Qt when available, else FFmpeg."""
    output_dir.mkdir(parents=True, exist_ok=True)
    frame_paths = [output_dir / f"{stem}.{start_frame + i:04d}.jpg" for i in range(count)]

    try:
        QtCore, QtGui, _QtWidgets, _binding, _app = _ensure_qt_app()
        for i, path in enumerate(frame_paths):
            img = QtGui.QImage(width, height, QtGui.QImage.Format_RGB32)
            bg = QtGui.QColor(35 + (i * 7) % 140, 48 + (i * 5) % 120, 72 + (i * 9) % 130)
            img.fill(bg)
            painter = QtGui.QPainter(img)
            try:
                # Moving colored block so frames are visibly distinct and non-uniform.
                bx = int(((i / max(1, count - 1)) * max(1, width - 80)))
                by = int(height * 0.45 + math.sin(i * 0.5) * (height * 0.2))
                painter.fillRect(bx, by, min(64, width), min(64, height), QtGui.QColor(235, 165, 65))
                painter.setPen(QtGui.QColor(220, 220, 220))
                painter.drawRect(0, 0, max(0, width - 1), max(0, height - 1))
            finally:
                painter.end()
            ok = img.save(str(path), "JPG", 90)
            if not ok or not path.is_file():
                raise RuntimeError(f"Failed to save synthetic JPG: {path}")
        return frame_paths
    except ImportError:
        pass

    if ffmpeg_exe is None:
        from scripts.ffmpeg_encode import discover_ffmpeg

        ffmpeg_exe = discover_ffmpeg()

    # Write raw RGB24 temp files and convert to JPG via FFmpeg (works even without lavfi, e.g. hffmpeg.exe).
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    with tempfile.TemporaryDirectory(prefix="ci_raw_") as raw_td:
        raw_path = Path(raw_td) / "frame.rgb"
        for i, path in enumerate(frame_paths):
            r = (35 + i * 7) % 200
            g = (48 + i * 5) % 200
            b = (72 + i * 9) % 200
            row_base = bytes((r, g, b)) * width
            stripe_y0 = (i * 17) % max(1, height - 32)
            stripe_row = bytes((235, 165, 65)) * width
            buf = bytearray()
            for y in range(height):
                buf.extend(stripe_row if stripe_y0 <= y < stripe_y0 + 32 else row_base)
            raw_path.write_bytes(buf)

            cmd = [
                str(ffmpeg_exe),
                "-y",
                "-hide_banner",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "rgb24",
                "-s",
                f"{width}x{height}",
                "-i",
                str(raw_path),
                "-frames:v",
                "1",
                "-q:v",
                "5",
                str(path),
            ]
            res = subprocess.run(
                cmd,
                shell=False,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                creationflags=creationflags,
            )
            if res.returncode != 0 or not path.is_file():
                err_text = res.stderr.decode("utf-8", errors="replace")[-800:]
                raise RuntimeError(f"Failed to generate synthetic JPG via FFmpeg rawvideo:\n{err_text}")
    return frame_paths


def generate_hip_scene(hip_path: Path = DEFAULT_HIP_PATH) -> Path:
    """Create a tiny 15-frame bouncing-sphere Apprentice ``.hipnc`` scene."""
    hou = _import_hou()
    if hou is None:
        raise RuntimeError("generate_hip_scene() must run inside hython.exe")

    from scripts.capture import validate_hipnc

    target = validate_hipnc(hip_path)
    target.parent.mkdir(parents=True, exist_ok=True)

    hou.hipFile.clear(suppress_save_prompt=True)
    hou.setFps(24.0)
    hou.playbar.setFrameRange(1, 15)
    hou.playbar.setPlaybackRange(1, 15)
    hou.setFrame(1)

    obj = hou.node("/obj")
    geo = obj.createNode("geo", "geo1")
    for child in list(geo.children()):
        child.destroy()
    sphere = geo.createNode("sphere", "sphere1")
    sphere.parm("type").set("poly")
    sphere.parm("radx").set(0.5)
    sphere.parm("rady").set(0.5)
    sphere.parm("radz").set(0.5)
    sphere.setDisplayFlag(True)
    sphere.setRenderFlag(True)

    ty_parm = geo.parm("ty")
    bounce_keys = [
        (1.0, 2.0),
        (5.0, 0.5),
        (8.0, 1.4),
        (12.0, 0.5),
        (15.0, 1.0),
    ]
    for frame, value in bounce_keys:
        kf = hou.Keyframe()
        kf.setFrame(frame)
        kf.setValue(value)
        ty_parm.setKeyframe(kf)

    cam = obj.createNode("cam", "cam1")
    cam.parmTuple("t").set((0.0, 1.2, 7.5))
    cam.parmTuple("r").set((-4.0, 0.0, 0.0))

    obj.layoutChildren()
    geo.layoutChildren()

    hou.hipFile.save(str(target))
    if not target.is_file() or target.stat().st_size == 0:
        raise RuntimeError(f"Saved .hipnc file missing or empty: {target}")
    return target


def _assert(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def _assert_raises(exc_type: type[BaseException], fn: Callable[[], Any], label: str) -> BaseException:
    try:
        fn()
    except exc_type as exc:
        return exc
    raise AssertionError(f"Expected {exc_type.__name__} for {label}")


def _assert_no_qt_imports(module_path: Path) -> None:
    tree = ast.parse(module_path.read_text(encoding="utf-8"), filename=str(module_path))
    banned = {"PySide6", "PySide2", "PyQt5", "PyQt6", "hutil", "QtCore", "QtGui", "QtWidgets"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                _assert(root not in banned, f"Qt/Houdini UI import forbidden in {module_path.name}: {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            root = mod.split(".")[0]
            _assert(root not in banned, f"Qt/Houdini UI import forbidden in {module_path.name}: from {mod}")
            for alias in node.names:
                _assert(alias.name not in banned, f"Qt/Houdini UI import forbidden in {module_path.name}: {alias.name}")


def _compare_images_pixels(img_a: Any, img_b: Any, rect: tuple[int, int, int, int]) -> float:
    """Return mean absolute RGB diff across the given (x, y, w, h) rect."""
    x0, y0, w, h = rect
    total = 0
    count = 0
    for y in range(y0, min(y0 + h, img_a.height(), img_b.height())):
        for x in range(x0, min(x0 + w, img_a.width(), img_b.width())):
            ca = img_a.pixelColor(x, y)
            cb = img_b.pixelColor(x, y)
            total += abs(ca.red() - cb.red()) + abs(ca.green() - cb.green()) + abs(ca.blue() - cb.blue())
            count += 3
    return (total / count) if count else 0.0


def run_unit_stage() -> str:
    from scripts import capture, ffmpeg_encode, install_shelf

    # 1. capture.py
    _assert(capture.validate_hipnc(Path("shot.hipnc")).suffix.lower() == ".hipnc", ".hipnc must pass")
    _assert(capture.validate_hipnc("SHOT.HIPNC").suffix.lower() == ".hipnc", ".HIPNC must pass")
    _assert_raises(capture.CaptureError, lambda: capture.validate_hipnc("shot.hip"), ".hip rejected")
    _assert_raises(capture.CaptureError, lambda: capture.validate_hipnc("shot.hiplc"), ".hiplc rejected")

    default_cfg = capture.CaptureConfig(start_frame=1, end_frame=10)
    _assert(default_cfg.width == 1280 and default_cfg.height == 720, "Default resolution must be 1280x720")
    capture.validate_config(default_cfg)
    for w, h in ((1920, 1080), (2560, 1440), (853, 481), (1, 1)):
        capture.validate_config(
            capture.CaptureConfig(start_frame=1, end_frame=5, width=w, height=h, fps=24.0, output_path=Path("out/a.mp4"))
        )
    for bad_cfg in (
        capture.CaptureConfig(start_frame=1, end_frame=5, width=0, height=720, output_path=Path("a.mp4")),
        capture.CaptureConfig(start_frame=1, end_frame=5, width=1280, height=-1, output_path=Path("a.mp4")),
        capture.CaptureConfig(start_frame=10, end_frame=5, output_path=Path("a.mp4")),
        capture.CaptureConfig(start_frame=1, end_frame=5, step=0, output_path=Path("a.mp4")),
        capture.CaptureConfig(start_frame=1, end_frame=5, fps=0.0, output_path=Path("a.mp4")),
        capture.CaptureConfig(start_frame=1, end_frame=5, fps=-24.0, output_path=Path("a.mp4")),
        capture.CaptureConfig(start_frame=1, end_frame=5, output_format="avi", output_path=Path("a.avi")),
    ):
        _assert_raises(capture.CaptureError, lambda c=bad_cfg: capture.validate_config(c), f"bad cfg {bad_cfg}")

    spaced_dir = Path(r"C:\tmp\flipbook test dir")
    h_pat, ff_pat = capture.build_frame_patterns(spaced_dir, stem="shot")
    _assert("$F4" in h_pat and "%04d" in ff_pat, f"Unexpected patterns: {h_pat}, {ff_pat}")
    _assert("\\" in h_pat and "\\" in ff_pat, "Patterns should use Windows backslashes")
    _assert('"' not in h_pat and '"' not in ff_pat and "'" not in ff_pat, "Patterns must be unquoted")
    _assert("flipbook test dir" in h_pat and "flipbook test dir" in ff_pat, "Spaces must be preserved")

    exp_paths = capture.expected_frame_paths(spaced_dir, 10, 14, step=2, stem="frame")
    _assert(
        [p.name for p in exp_paths] == ["frame.0010.jpg", "frame.0012.jpg", "frame.0014.jpg"],
        f"Unexpected expected_frame_paths: {exp_paths}",
    )

    with tempfile.TemporaryDirectory(prefix="ci_staging_") as td:
        stg = Path(td) / "stage"
        stg.mkdir()
        (stg / "frame.0001.jpg").write_bytes(b"jpg")
        capture.cleanup_staging(stg)
        _assert(not stg.exists(), "cleanup_staging must remove staging dir")
        capture.cleanup_staging(None)
        capture.cleanup_staging(stg)

    # 2. ffmpeg_encode.py (Qt-free + discovery + probing + command builder)
    _assert_no_qt_imports(SCRIPTS_DIR / "ffmpeg_encode.py")
    # Also ensure EncodeWorker.run never touches Qt widgets directly and uses QueuedConnection.
    pui_src = (SCRIPTS_DIR / "player_ui.py").read_text(encoding="utf-8")
    _assert("worker.terminate()" not in pui_src, "Unsafe QThread.terminate() must not be used in player_ui.py")
    _assert("QueuedConnection" in pui_src, "EncodeWorker signals must use Qt.QueuedConnection")
    _assert("stdout=subprocess.DEVNULL" in (SCRIPTS_DIR / "ffmpeg_encode.py").read_text(encoding="utf-8"),
            "ffmpeg_encode.py must use stdout=subprocess.DEVNULL (no drain thread)")
    pui_tree = ast.parse(pui_src, filename="player_ui.py")
    for node in pui_tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "EncodeWorker":
            for item in node.body:
                if isinstance(item, ast.FunctionDef) and item.name == "run":
                    for sub in ast.walk(item):
                        if isinstance(sub, ast.Attribute) and sub.attr in {
                            "setText", "setValue", "setEnabled", "setVisible", "setImage", "set_image", "update"
                        }:
                            raise AssertionError(f"EncodeWorker.run() must never mutate Qt widget via .{sub.attr}")

    with tempfile.TemporaryDirectory(prefix="ci_ffmpeg_disc_") as td:
        root = Path(td)
        pdg_exe = root / "pdg" / "ffmpeg.exe"
        pdg_exe.parent.mkdir(parents=True)
        pdg_exe.write_bytes(b"fake")

        hfs_dir = root / "hfs"
        hfs_hffmpeg = hfs_dir / "bin" / "hffmpeg.exe"
        hfs_hffmpeg.parent.mkdir(parents=True)
        hfs_hffmpeg.write_bytes(b"fake")

        path_ffmpeg = root / "pathbin" / "ffmpeg.exe"
        path_ffmpeg.parent.mkdir(parents=True)
        path_ffmpeg.write_bytes(b"fake")

        # Valid PDG_FFMPEG wins over HFS and PATH
        with (
            mock.patch.dict(os.environ, {"PDG_FFMPEG": str(pdg_exe), "HFS": str(hfs_dir)}, clear=False),
            mock.patch.object(ffmpeg_encode, "_probe_executable", return_value=(True, "")),
        ):
            warns: list[str] = []
            found = ffmpeg_encode.discover_ffmpeg(warnings=warns)
            _assert(Path(found) == pdg_exe, f"Expected PDG_FFMPEG {pdg_exe}, got {found}")
            _assert(not warns, f"Unexpected warnings for valid PDG_FFMPEG: {warns}")

        # Invalid/missing PDG_FFMPEG warns and falls through to $HFS/bin/hffmpeg.exe
        bad_pdg = str(root / "missing" / "broken_ffmpeg.exe")
        with (
            mock.patch.dict(os.environ, {"PDG_FFMPEG": bad_pdg, "HFS": str(hfs_dir)}, clear=False),
            mock.patch.object(ffmpeg_encode, "_probe_executable", return_value=(True, "")),
        ):
            warns = []
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                found = ffmpeg_encode.discover_ffmpeg(warnings=warns)
            _assert(Path(found) == hfs_hffmpeg, f"Expected HFS fallback {hfs_hffmpeg}, got {found}")
            _assert(bool(warns) or bool(caught), "Invalid PDG_FFMPEG must emit a warning")

        # Existing but broken PDG_FFMPEG warns and falls through to $HFS/bin/hffmpeg.exe
        def _probe_except_pdg(exe: Path, check_encoders: bool = True) -> tuple[bool, str]:
            if Path(exe) == pdg_exe:
                return False, "simulated broken executable"
            return True, ""

        with (
            mock.patch.dict(os.environ, {"PDG_FFMPEG": str(pdg_exe), "HFS": str(hfs_dir)}, clear=False),
            mock.patch.object(ffmpeg_encode, "_probe_executable", side_effect=_probe_except_pdg),
        ):
            warns = []
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                found = ffmpeg_encode.discover_ffmpeg(warnings=warns)
            _assert(Path(found) == hfs_hffmpeg, f"Expected HFS fallback on broken PDG_FFMPEG, got {found}")
            _assert(bool(warns) and bool(caught), "Broken PDG_FFMPEG must record and emit warning")

        # Unset PDG_FFMPEG & no HFS falls through to PATH
        env_clean = {k: v for k, v in os.environ.items() if k not in ("PDG_FFMPEG", "HFS")}
        with (
            mock.patch.dict(os.environ, env_clean, clear=True),
            mock.patch.object(ffmpeg_encode, "_resolve_hfs_roots", return_value=[]),
            mock.patch.object(ffmpeg_encode, "_probe_executable", return_value=(True, "")),
            mock.patch("shutil.which", side_effect=lambda name: str(path_ffmpeg) if name == "ffmpeg" else None),
        ):
            found = ffmpeg_encode.discover_ffmpeg()
            _assert(Path(found) == path_ffmpeg, f"Expected PATH fallback {path_ffmpeg}, got {found}")

        # Total failure lists checked paths
        with (
            mock.patch.dict(os.environ, {**env_clean, "PDG_FFMPEG": bad_pdg}, clear=True),
            mock.patch.object(ffmpeg_encode, "_resolve_hfs_roots", return_value=[root / "no_hfs"]),
            mock.patch("shutil.which", return_value=None),
        ):
            with warnings.catch_warnings(record=True):
                warnings.simplefilter("always")
                exc = _assert_raises(
                    ffmpeg_encode.FFmpegNotFoundError,
                    lambda: ffmpeg_encode.discover_ffmpeg(hfs_hint=root / "no_hfs"),
                    "all ffmpeg sources missing",
                )
            msg = str(exc)
            _assert("PDG_FFMPEG" in msg and "no_hfs" in msg and "PATH" in msg, f"Missing checked locations: {msg}")

    # probe_h264_encoder mocks
    fake_proc = mock.MagicMock()
    fake_proc.returncode = 0
    fake_proc.stderr = ""

    fake_proc.stdout = " V..... libx264  H.264\n V..... libopenh264  Cisco\n"
    with mock.patch("subprocess.run", return_value=fake_proc):
        _assert(ffmpeg_encode.probe_h264_encoder(Path("ffmpeg.exe")) == "libx264", "Should prefer libx264")

    fake_proc.stdout = " V..... libopenh264  Cisco\n V..... h264_nvenc  NV\n V..... h264_amf  AMF\n V..... libsvtav1  AV1\n"
    with mock.patch("subprocess.run", return_value=fake_proc):
        _assert(ffmpeg_encode.probe_h264_encoder(Path("hffmpeg.exe")) == "libopenh264", "Should select libopenh264")

    fake_proc.stdout = " V..... libvpx-vp9  VP9\n"
    with mock.patch("subprocess.run", return_value=fake_proc):
        _assert_raises(
            ffmpeg_encode.EncodeError,
            lambda: ffmpeg_encode.probe_h264_encoder(Path("hffmpeg.exe")),
            "no h264 encoder",
        )

    # build_encode_command checks
    in_pat = r"C:\tmp\with spaces\frame.%04d.jpg"
    out_mp4 = Path(r"C:\tmp\out with spaces\clip.mp4")
    cmd_x264 = ffmpeg_encode.build_encode_command(Path("ffmpeg.exe"), in_pat, out_mp4, 24.0, 1001, "libx264")
    _assert(isinstance(cmd_x264, list) and all(isinstance(a, str) for a in cmd_x264), "Command must be list[str]")
    _assert(in_pat in cmd_x264 and str(out_mp4) in cmd_x264, "Unquoted paths with spaces/backslashes must be intact")
    _assert("pad=ceil(iw/2)*2:ceil(ih/2)*2" in cmd_x264, "Odd-dim pad filter missing")
    _assert("-crf" in cmd_x264 and "-b:v" not in cmd_x264, "libx264 must use -crf")
    _assert("-an" in cmd_x264 and "-pix_fmt" in cmd_x264 and "yuv420p" in cmd_x264, "Missing yuv420p/-an flags")

    cmd_oh264 = ffmpeg_encode.build_encode_command(Path("hffmpeg.exe"), in_pat, out_mp4, 24.0, 1, "libopenh264")
    _assert("-b:v" in cmd_oh264 and "-crf" not in cmd_oh264, "libopenh264 must use -b:v")
    _assert("pad=ceil(iw/2)*2:ceil(ih/2)*2" in cmd_oh264, "libopenh264 odd-dim pad filter missing")

    # 3. install_shelf.py checks
    with tempfile.TemporaryDirectory(prefix="ci_shelf_") as td:
        shelf_dir = Path(td) / "toolbar with spaces"
        fake_scripts = Path(td) / "repo scripts"
        fake_scripts.mkdir(parents=True)

        # Dry run must not create dir or file
        dry_path = install_shelf.install_shelf(shelf_dir=shelf_dir, scripts_dir=fake_scripts, dry_run=True)
        _assert(not shelf_dir.exists() and not dry_path.exists(), "dry_run must not write files")

        # Install + unrelated file safety
        shelf_dir.mkdir(parents=True)
        unrelated = shelf_dir / "other.shelf"
        unrelated.write_text("<shelfDocument/>", encoding="utf-8")

        installed = install_shelf.install_shelf(shelf_dir=shelf_dir, scripts_dir=fake_scripts)
        _assert(installed.is_file(), "Installed shelf file missing")
        xml_text_1 = installed.read_text(encoding="utf-8")
        root_el = ET.fromstring(xml_text_1)
        tool_el = root_el.find("tool")
        _assert(tool_el is not None and tool_el.attrib.get("label") == "Flipbook", "Missing Flipbook <tool>")
        script_el = tool_el.find("script")
        _assert(script_el is not None and script_el.text, "Missing <script> body")
        compile(script_el.text, "<shelf_script>", "exec")
        _assert("launch_panel.launch_panel()" in script_el.text, "Shelf script must call launch_panel.launch_panel()")
        _assert(str(fake_scripts.resolve()) in script_el.text or repr(str(fake_scripts.resolve())) in script_el.text,
                "Shelf script must reference scripts_dir")

        # Idempotency
        install_shelf.install_shelf(shelf_dir=shelf_dir, scripts_dir=fake_scripts)
        xml_text_2 = installed.read_text(encoding="utf-8")
        _assert(xml_text_1 == xml_text_2, "Shelf install must be idempotent")
        _assert(unrelated.read_text(encoding="utf-8") == "<shelfDocument/>", "Unrelated shelf touched")

        # Uninstall dry-run + real
        _assert(install_shelf.uninstall_shelf(shelf_dir=shelf_dir, dry_run=True) is True, "uninstall dry-run should report True")
        _assert(installed.exists(), "uninstall dry-run must keep file")
        _assert(install_shelf.uninstall_shelf(shelf_dir=shelf_dir) is True, "uninstall should remove file")
        _assert(not installed.exists(), "Shelf file should be deleted after uninstall")
        _assert(unrelated.exists(), "Unrelated shelf must survive uninstall")
        _assert(install_shelf.uninstall_shelf(shelf_dir=shelf_dir) is False, "Second uninstall should return False")

    return "capture, ffmpeg_encode (Qt-free), install_shelf checks passed"


def _run_hython_checks_in_process() -> str:
    hou = _import_hou()
    if hou is None:
        raise RuntimeError("_run_hython_checks_in_process called outside hython")

    from scripts import capture, ffmpeg_encode, player_ui

    ver = hou.applicationVersion()
    _assert(isinstance(ver, tuple) and len(ver) == 3, f"Unexpected applicationVersion: {ver}")
    _assert(hou.isUIAvailable() is False, "Expected hou.isUIAvailable() to be False in hython")

    _QtCore, QtGui, _QtWidgets, binding = player_ui.load_qt()
    _assert(binding == "hutil.Qt", f"Expected hutil.Qt in hython, got {binding}")

    # Test built-in discovery with PDG_FFMPEG unset
    saved_pdg = os.environ.pop("PDG_FFMPEG", None)
    try:
        discovered = ffmpeg_encode.discover_ffmpeg()
        _assert(
            discovered.name.lower() in ("hffmpeg.exe", "ffmpeg.exe"),
            f"Expected Houdini built-in FFmpeg, got {discovered}",
        )
        encoder = ffmpeg_encode.probe_h264_encoder(discovered)
        _assert(encoder in ffmpeg_encode.ENCODER_PRIORITY, f"Unexpected encoder: {encoder}")
    finally:
        if saved_pdg is not None:
            os.environ["PDG_FFMPEG"] = saved_pdg

    # Generate and reload test_scene.hipnc
    hip_path = generate_hip_scene(DEFAULT_HIP_PATH)
    hou.hipFile.load(str(hip_path), suppress_save_prompt=True)
    _assert(hou.node("/obj/geo1/sphere1") is not None, "sphere1 missing after reload")
    _assert(hou.node("/obj/cam1") is not None, "cam1 missing after reload")

    # Headless capture_frames must fail loudly (no /out/opengl fallback)
    cfg = capture.CaptureConfig(
        start_frame=1,
        end_frame=15,
        width=853,
        height=481,
        fps=24.0,
        output_path=REPO_ROOT / "previs" / "headless_should_fail.mp4",
    )
    exc = _assert_raises(
        capture.CaptureError,
        lambda: capture.capture_frames(cfg),
        "capture_frames in headless hython",
    )
    _assert(
        "happrentice" in str(exc).lower() or "sceneviewer" in str(exc).lower() or "ui" in str(exc).lower(),
        f"CaptureError message should explain UI requirement: {exc}",
    )

    # Synthetic 15 JPGs (odd 853x481 in spaced dir) + overlay + encode_mp4
    with tempfile.TemporaryDirectory(prefix="ci hython e2e ") as td:
        work = Path(td)
        frames_dir = work / "frames with spaces"
        frames = _write_synthetic_jpg_frames(frames_dir, 15, 853, 481, start_frame=1)
        before_img = QtGui.QImage(str(frames[0]))
        capture.apply_frame_overlay(frames, start_frame=1, step=1)
        after_img = QtGui.QImage(str(frames[0]))
        top_left_diff = _compare_images_pixels(before_img, after_img, (0, 0, 120, 40))
        bottom_right_diff = _compare_images_pixels(before_img, after_img, (733, 441, 120, 40))
        _assert(top_left_diff > 5.0, f"Overlay did not visibly modify top-left corner (diff={top_left_diff:.2f})")
        _assert(bottom_right_diff < 5.0, f"Overlay unexpectedly modified bottom-right corner (diff={bottom_right_diff:.2f})")

        _h_pat, ff_pat = capture.build_frame_patterns(frames_dir)
        out_mp4 = work / "out clip.mp4"
        ff_exe = ffmpeg_encode.discover_ffmpeg()
        enc = ffmpeg_encode.probe_h264_encoder(ff_exe)
        ffmpeg_encode.encode_mp4(ff_exe, ff_pat, out_mp4, fps=24.0, start_number=1, encoder=enc)
        _assert(out_mp4.is_file() and out_mp4.stat().st_size > 0, "hython encode_mp4 produced empty/missing output")
        size = out_mp4.stat().st_size

    return f"Houdini {'.'.join(map(str, ver))}, binding={binding}, ffmpeg={discovered.name} ({encoder}), hip={hip_path.name}, mp4={size} bytes"


def run_hython_stage(skip_hython: bool, ffmpeg_path: Path | None) -> str:
    if _import_hou() is not None:
        return _run_hython_checks_in_process()

    if skip_hython:
        raise SkipStage("--skip-hython specified")

    hython_exe = _find_hython_exe()
    if hython_exe is None:
        raise RuntimeError("hython.exe not found (pass --skip-hython to skip)")

    cmd = [str(hython_exe), str(Path(__file__).resolve()), "--hython-only"]
    if ffmpeg_path is not None:
        cmd.extend(["--ffmpeg-path", str(ffmpeg_path)])
    res = subprocess.run(cmd, shell=False, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if res.returncode != 0:
        tail = (res.stdout + "\n" + res.stderr)[-1200:].strip()
        raise RuntimeError(f"hython subprocess failed (rc={res.returncode}):\n{tail}")
    return f"Passed via {hython_exe.name}"


def run_offscreen_qt_stage() -> str:
    try:
        QtCore, QtGui, QtWidgets, binding, app = _ensure_qt_app()
    except ImportError as exc:
        raise SkipStage(f"No Qt binding available: {exc}")

    from scripts import capture, ffmpeg_encode, player_ui

    # 1. Window construction & defaults
    win = player_ui.FlipbookPlayerWindow()
    try:
        _assert(win.width_spin.value() == 1280, f"Default width expected 1280, got {win.width_spin.value()}")
        _assert(win.height_spin.value() == 720, f"Default height expected 720, got {win.height_spin.value()}")
        _assert("#2b2b2b" in player_ui.STYLESHEET.lower(), "Stylesheet must include dark #2b2b2b background")
        _assert(not win.cancel_button.isEnabled(), "Cancel button must start disabled")

        # 2. Viewport: Fit, 1:1, cursor-anchored wheel zoom, middle-drag pan, Reset Zoom
        vp = win.viewport
        vp.resize(640, 360)
        win.resize(900, 650)
        test_img = QtGui.QImage(1280, 720, QtGui.QImage.Format_RGB32)
        test_img.fill(QtGui.QColor(40, 60, 80))
        vp.set_image(test_img)
        app.processEvents()

        vp.fit_to_view()
        app.processEvents()
        fit_zoom = vp.zoom_factor
        _assert(fit_zoom < 1.0, f"Fit zoom should scale down 1280x720 in 640x360, got {fit_zoom}")
        _assert(vp.view_mode == "fit", f"Expected view_mode='fit', got {vp.view_mode}")

        vp.set_zoom_1to1()
        app.processEvents()
        _assert(abs(vp.zoom_factor - 1.0) < 1e-6, f"1:1 zoom should be 1.0, got {vp.zoom_factor}")
        _assert(vp.view_mode == "1:1", f"Expected view_mode='1:1', got {vp.view_mode}")

        # Cursor-anchored zoom drift check (<= 1 px)
        anchor = QtCore.QPointF(210.0, 145.0)
        img_w, img_h = test_img.width(), test_img.height()
        vp_w, vp_h = vp.width(), vp.height()

        def view_to_image(pt: Any) -> tuple[float, float]:
            z = vp.zoom_factor
            pan = vp.pan_offset
            cx = vp_w / 2.0 + pan.x()
            cy = vp_h / 2.0 + pan.y()
            return ((pt.x() - cx) / z + img_w / 2.0, (pt.y() - cy) / z + img_h / 2.0)

        before_pt = view_to_image(anchor)
        vp.zoom_at(anchor, 1.5)
        after_pt = view_to_image(anchor)
        drift_x = abs(after_pt[0] - before_pt[0]) * vp.zoom_factor
        drift_y = abs(after_pt[1] - before_pt[1]) * vp.zoom_factor
        _assert(
            drift_x <= 1.0 and drift_y <= 1.0,
            f"Cursor-anchored zoom drifted too far: dx={drift_x:.3f}px, dy={drift_y:.3f}px",
        )

        # Middle-mouse drag pan
        pan_before = QtCore.QPointF(vp.pan_offset)
        p0 = QtCore.QPointF(100.0, 100.0)
        p1 = QtCore.QPointF(145.0, 130.0)
        btn_mid = QtCore.Qt.MouseButton.MiddleButton
        no_mod = QtCore.Qt.KeyboardModifier.NoModifier
        ev_type = QtCore.QEvent.Type

        def make_mouse(etype: Any, pos: Any, button: Any, buttons: Any) -> Any:
            try:
                return QtGui.QMouseEvent(etype, pos, pos, button, buttons, no_mod)
            except TypeError:
                return QtGui.QMouseEvent(etype, pos, button, buttons, no_mod)

        vp.mousePressEvent(make_mouse(ev_type.MouseButtonPress, p0, btn_mid, btn_mid))
        vp.mouseMoveEvent(make_mouse(ev_type.MouseMove, p1, QtCore.Qt.MouseButton.NoButton, btn_mid))
        vp.mouseReleaseEvent(make_mouse(ev_type.MouseButtonRelease, p1, btn_mid, QtCore.Qt.MouseButton.NoButton))
        pan_after = vp.pan_offset
        _assert(
            abs(pan_after.x() - pan_before.x()) > 1.0 or abs(pan_after.y() - pan_before.y()) > 1.0,
            f"Middle-drag did not update pan_offset: {pan_before} -> {pan_after}",
        )

        vp.reset_zoom()
        _assert(vp.view_mode == "fit", f"reset_zoom must restore fit mode, got {vp.view_mode}")

        # 2b. Full HiDPI matrix: Fit -> Zoom -> Pan (clamped) -> Resize -> DPR change -> Reset
        def _send_resize(widget: Any, new_w: int, new_h: int) -> None:
            old_size = widget.size()
            widget.resize(new_w, new_h)
            widget.resizeEvent(QtGui.QResizeEvent(QtCore.QSize(new_w, new_h), old_size))

        odd_img = QtGui.QImage(853, 481, QtGui.QImage.Format_RGB32)
        odd_img.fill(QtGui.QColor(55, 75, 95))
        for dpr in (1.0, 1.25, 1.5, 2.0):
            with mock.patch.object(vp, "devicePixelRatioF", return_value=dpr):
                _send_resize(vp, 640, 360)
                vp.set_image(odd_img)
                vp.fit_to_view()
                app.processEvents()

                # Fit fills at least one axis cleanly with zero pan offset
                fit_scale = vp.effective_scale
                fit_w = 853.0 * fit_scale
                fit_h = 481.0 * fit_scale
                _assert(abs(vp.pan_offset.x()) < 1e-6 and abs(vp.pan_offset.y()) < 1e-6,
                        f"Fit pan must be zero at dpr={dpr}")
                _assert(fit_w <= 640.01 and fit_h <= 360.01, f"Fit overflow at dpr={dpr}: {fit_w}x{fit_h}")
                _assert(abs(fit_w - 640.0) < 0.5 or abs(fit_h - 360.0) < 0.5,
                        f"Fit did not fill viewport at dpr={dpr}: {fit_w}x{fit_h}")

                # 1:1 maps to exact physical pixels on HiDPI displays
                vp.set_zoom_1to1()
                _assert(abs(vp.zoom_factor - 1.0) < 1e-6, f"1:1 zoom_factor must be 1.0 at dpr={dpr}")
                _assert(abs(vp.effective_scale - (1.0 / dpr)) < 1e-6,
                        f"1:1 effective_scale must be 1/dpr ({1.0/dpr}) at dpr={dpr}, got {vp.effective_scale}")

                # Repeated cursor-anchored zooms from Fit keep anchor pixel fixed
                vp.fit_to_view()
                anchor = QtCore.QPointF(215.0, 140.0)
                img_anchor_0 = vp.view_to_image(anchor)
                # Round-trip check
                rt = vp.image_to_view(img_anchor_0)
                _assert(abs(rt.x() - anchor.x()) < 1e-4 and abs(rt.y() - anchor.y()) < 1e-4,
                        f"view/image round-trip mismatch at dpr={dpr}")

                for factor in (1.5, 1.35, 1.25):
                    vp.zoom_at(anchor, factor)
                    img_anchor_now = vp.view_to_image(anchor)
                    dx = abs(img_anchor_now.x() - img_anchor_0.x()) * vp.effective_scale
                    dy = abs(img_anchor_now.y() - img_anchor_0.y()) * vp.effective_scale
                    _assert(dx <= 0.5 and dy <= 0.5,
                            f"HiDPI zoom anchor drifted at dpr={dpr}, factor={factor}: dx={dx:.4f}, dy={dy:.4f}")

                # Over-pan via middle-drag must clamp so image never drifts off-screen
                cur_scale = vp.effective_scale
                draw_w = 853.0 * cur_scale
                draw_h = 481.0 * cur_scale
                max_x = abs(draw_w - 640.0) / 2.0
                max_y = abs(draw_h - 360.0) / 2.0
                vp.mousePressEvent(make_mouse(ev_type.MouseButtonPress, QtCore.QPointF(100.0, 100.0), btn_mid, btn_mid))
                vp.mouseMoveEvent(make_mouse(ev_type.MouseMove, QtCore.QPointF(5000.0, -5000.0),
                                             QtCore.Qt.MouseButton.NoButton, btn_mid))
                vp.mouseReleaseEvent(make_mouse(ev_type.MouseButtonRelease, QtCore.QPointF(5000.0, -5000.0),
                                                btn_mid, QtCore.Qt.MouseButton.NoButton))
                _assert(abs(vp.pan_offset.x() - max_x) < 1e-4 and abs(vp.pan_offset.y() - (-max_y)) < 1e-4,
                        f"Pan not clamped at dpr={dpr}: pan={vp.pan_offset}, max=({max_x}, {max_y})")

                # Resize across draw==view boundary (shrink, grow past image, shrink back) re-clamps pan
                for new_w, new_h in ((480, 270), (1400, 900), (2400, 1500), (1600, 912), (640, 360)):
                    _send_resize(vp, new_w, new_h)
                    app.processEvents()
                    rmax_x = abs(853.0 * vp.effective_scale - float(new_w)) / 2.0
                    rmax_y = abs(481.0 * vp.effective_scale - float(new_h)) / 2.0
                    _assert(abs(vp.pan_offset.x()) <= rmax_x + 1e-4 and abs(vp.pan_offset.y()) <= rmax_y + 1e-4,
                            f"Resize ({new_w}x{new_h}) did not clamp pan at dpr={dpr}: {vp.pan_offset}")

                # Reset restores fit baseline
                vp.reset_zoom()
                _assert(vp.view_mode == "fit", f"Reset did not restore fit at dpr={dpr}")
                _assert(abs(vp.pan_offset.x()) < 1e-6 and abs(vp.pan_offset.y()) < 1e-6,
                        f"Reset did not clear pan at dpr={dpr}")

        # Dynamic DPR transition (moving window from 1.0 to 2.0 monitor) re-clamps safely
        with mock.patch.object(vp, "devicePixelRatioF", return_value=1.0):
            _send_resize(vp, 640, 360)
            vp.set_image(odd_img)
            vp.set_zoom_1to1()
            vp.mousePressEvent(make_mouse(ev_type.MouseButtonPress, QtCore.QPointF(100.0, 100.0), btn_mid, btn_mid))
            vp.mouseMoveEvent(make_mouse(ev_type.MouseMove, QtCore.QPointF(500.0, 500.0),
                                         QtCore.Qt.MouseButton.NoButton, btn_mid))
            vp.mouseReleaseEvent(make_mouse(ev_type.MouseButtonRelease, QtCore.QPointF(500.0, 500.0),
                                            btn_mid, QtCore.Qt.MouseButton.NoButton))
        with mock.patch.object(vp, "devicePixelRatioF", return_value=2.0):
            vp._sync_dpr()
            dmax_x = abs(853.0 * vp.effective_scale - 640.0) / 2.0
            dmax_y = abs(481.0 * vp.effective_scale - 360.0) / 2.0
            _assert(abs(vp.pan_offset.x()) <= dmax_x + 1e-4 and abs(vp.pan_offset.y()) <= dmax_y + 1e-4,
                    f"DPR change did not re-clamp pan: {vp.pan_offset}")

        # Restore normal viewport image/mode for subsequent checks
        vp.reset_zoom()

        # 3. Playback + Overlay + FrameCache + Open Output Folder
        with tempfile.TemporaryDirectory(prefix="ci_qt_") as td:
            work = Path(td)
            frames = _write_synthetic_jpg_frames(work / "seq", 6, 320, 180, start_frame=10)

            # Overlay check
            before_ov = QtGui.QImage(str(frames[0]))
            capture.apply_frame_overlay([frames[0]], start_frame=10, step=1)
            after_ov = QtGui.QImage(str(frames[0]))
            _assert(
                _compare_images_pixels(before_ov, after_ov, (0, 0, 100, 35)) > 5.0,
                "apply_frame_overlay must draw visible top-left pill",
            )

            win.load_sequence(frames, start_frame=10)
            app.processEvents()
            _assert(win.scrubber_slider.maximum() == 5, f"Expected slider max 5, got {win.scrubber_slider.maximum()}")
            win.scrubber_slider.setValue(3)
            app.processEvents()
            _assert("13" in win.frame_label.text() or "3" in win.frame_label.text(),
                    f"Frame label did not update on scrub: {win.frame_label.text()}")

            # Play with Loop=True wraps
            win.set_fps_override(60.0)
            win.set_loop(True)
            win.set_frame(4)
            win.toggle_play()
            deadline = time.monotonic() + 0.5
            wrapped = False
            while time.monotonic() < deadline:
                app.processEvents()
                if win.scrubber_slider.value() < 4:
                    wrapped = True
                    break
                time.sleep(0.01)
            win.toggle_play()
            _assert(wrapped, "Loop=True playback did not wrap past end")

            # Play with Loop=False stops at end
            win.set_loop(False)
            win.set_frame(4)
            win.toggle_play()
            deadline = time.monotonic() + 0.5
            while time.monotonic() < deadline:
                app.processEvents()
                time.sleep(0.01)
            _assert(win.scrubber_slider.value() == 5, f"Loop=False should stop at end (5), got {win.scrubber_slider.value()}")

            # FrameCache LRU cap + disk reload
            _assert(
                player_ui.FrameCache().max_bytes == 512 * 1024 * 1024,
                "Default FrameCache cap must be 512 MiB",
            )
            sample = QtGui.QImage(str(frames[0]))
            sample_bytes = max(1, sample.sizeInBytes() if hasattr(sample, "sizeInBytes") else sample.byteCount())
            cap_cache = player_ui.FrameCache(max_bytes=int(sample_bytes * 2.2))
            for fp in frames[:4]:
                img = cap_cache.get(fp)
                _assert(not img.isNull(), f"FrameCache loaded null image for {fp}")
            _assert(cap_cache.current_bytes <= cap_cache.max_bytes, "FrameCache exceeded max_bytes")
            _assert(not cap_cache.contains(frames[0]), "Oldest frame should be evicted under LRU cap")
            _assert(cap_cache.contains(frames[3]), "Newest frame should remain cached")
            reloaded = cap_cache.get(frames[0])
            _assert(not reloaded.isNull(), "Evicted frame must reload from disk")

            # Open Output Folder (mocked)
            target_out = work / "out" / "clip.mp4"
            target_out.parent.mkdir(parents=True, exist_ok=True)
            win.output_path_edit.setText(str(target_out))
            opened_calls: list[Any] = []
            with (
                mock.patch.object(QtGui.QDesktopServices, "openUrl", side_effect=lambda u: opened_calls.append(u) or True),
                mock.patch("os.startfile", side_effect=lambda p: opened_calls.append(p), create=True),
            ):
                ok = win.open_output_folder()
            _assert(ok is True and bool(opened_calls), "open_output_folder must invoke OS opener and return True")

            # Cancel encode enable/disable + cleanup (if FFmpeg available)
            try:
                ff_exe = ffmpeg_encode.discover_ffmpeg()
                enc = ffmpeg_encode.probe_h264_encoder(ff_exe)
            except (ffmpeg_encode.FFmpegNotFoundError, ffmpeg_encode.EncodeError):
                ff_exe = None
                enc = None

            if ff_exe is not None and enc is not None:
                cancel_stg = work / "cancel stage spaces"
                cancel_frames = _write_synthetic_jpg_frames(cancel_stg, 60, 853, 481, start_frame=1, ffmpeg_exe=ff_exe)
                cancel_mp4 = work / "cancel output clip.mp4"
                win.start_encode(
                    frame_paths=cancel_frames,
                    output_mp4=cancel_mp4,
                    fps=24.0,
                    start_number=1,
                    staging_dir=cancel_stg,
                    ffmpeg_exe=ff_exe,
                    encoder=enc,
                )
                ctrl_1 = win._encode_controller
                app.processEvents()
                _assert(win.cancel_button.isEnabled(), "Cancel button must be enabled during active encode")
                win.cancel_encode(wait_timeout_ms=3000)
                app.processEvents()
                _assert(not win.cancel_button.isEnabled(), "Cancel button must disable after cancel")
                _assert(ctrl_1.active_pid() is None, "FFmpeg PID must be reaped after cancel")
                _assert(not cancel_mp4.exists(), "Partial .mp4 must be deleted after cancel")
                _assert(not cancel_stg.exists(), "Staging dir must be deleted after cancel")

                # Start a second encode and close the panel mid-encode (must kill FFmpeg, use fresh controller, clean up)
                close_stg = work / "close stage spaces"
                close_frames = _write_synthetic_jpg_frames(close_stg, 60, 853, 481, start_frame=1, ffmpeg_exe=ff_exe)
                close_mp4 = work / "close output clip.mp4"
                win.start_encode(
                    frame_paths=close_frames,
                    output_mp4=close_mp4,
                    fps=24.0,
                    start_number=1,
                    staging_dir=close_stg,
                    ffmpeg_exe=ff_exe,
                    encoder=enc,
                )
                ctrl_2 = win._encode_controller
                _assert(ctrl_2 is not ctrl_1, "Each start_encode() must use a fresh EncodeController")
                app.processEvents()
                win.close()
                app.processEvents()
                _assert(ctrl_2.active_pid() is None, "FFmpeg PID must be reaped on window close")
                _assert(not close_mp4.exists(), "Partial .mp4 must be deleted on window close")
                _assert(not close_stg.exists(), "Staging dir must be deleted on window close")
    finally:
        win.close()
        app.processEvents()

    return f"Qt ({binding}) UI, viewport, playback, cache, overlay, open-folder, cancel checks passed"


def run_encode_e2e_stage() -> str:
    from scripts import capture, ffmpeg_encode

    ff_exe = ffmpeg_encode.discover_ffmpeg()
    encoder = ffmpeg_encode.probe_h264_encoder(ff_exe)

    with tempfile.TemporaryDirectory(prefix="ci e2e spaces ") as td:
        work = Path(td)
        frames_dir = work / "odd frames dir"
        frames = _write_synthetic_jpg_frames(frames_dir, 15, 853, 481, start_frame=1, ffmpeg_exe=ff_exe)
        _h_pat, ff_pat = capture.build_frame_patterns(frames_dir)

        out_mp4 = work / "output clip.mp4"
        progress_seen: list[int] = []
        result_path = ffmpeg_encode.encode_mp4(
            ff_exe,
            ff_pat,
            out_mp4,
            fps=24.0,
            start_number=1,
            encoder=encoder,
            on_progress=progress_seen.append,
        )
        _assert(result_path.is_file() and result_path.stat().st_size > 0, "E2E MP4 missing or empty")
        mp4_size = result_path.stat().st_size

        # Mid-encode cancel test (180 frames of 1280x720 built quickly by copying 6 unique frames)
        cancel_dir = work / "cancel frames dir"
        base_frames = _write_synthetic_jpg_frames(cancel_dir, 6, 1280, 720, start_frame=1, ffmpeg_exe=ff_exe)
        for i in range(7, 241):
            shutil.copy2(base_frames[(i - 1) % len(base_frames)], cancel_dir / f"frame.{i:04d}.jpg")
        _h_cpat, ff_cpat = capture.build_frame_patterns(cancel_dir)
        cancel_mp4 = work / "cancelled output.mp4"

        controller = ffmpeg_encode.EncodeController()
        outcome: dict[str, Any] = {"exc": None, "done": False}
        started = threading.Event()

        def worker() -> None:
            started.set()
            try:
                ffmpeg_encode.encode_mp4(
                    ff_exe,
                    ff_cpat,
                    cancel_mp4,
                    fps=24.0,
                    start_number=1,
                    encoder=encoder,
                    on_progress=lambda _f: controller.cancel(timeout=2.0),
                    controller=controller,
                )
            except BaseException as exc:
                outcome["exc"] = exc
            finally:
                outcome["done"] = True

        t = threading.Thread(target=worker, daemon=True)
        t.start()
        started.wait(timeout=2.0)

        # Fallback cancel trigger in case encoder hasn't emitted frame= yet.
        deadline = time.monotonic() + 2.0
        while not outcome["done"] and time.monotonic() < deadline:
            if controller.is_cancelled():
                break
            time.sleep(0.02)
        if not outcome["done"] and not controller.is_cancelled():
            controller.cancel(timeout=2.0)

        t.join(timeout=6.0)
        _assert(not t.is_alive(), "Encode worker thread did not exit after cancel")
        _assert(controller.active_pid() is None, "FFmpeg PID must be reaped (no zombie process)")
        _assert(
            isinstance(outcome["exc"], ffmpeg_encode.EncodeCancelledError),
            f"Expected EncodeCancelledError, got {outcome['exc']!r}",
        )
        _assert(not cancel_mp4.exists(), "Partial .mp4 must be deleted on cancel")

    return f"ffmpeg={ff_exe.name} ({encoder}), odd 853x481 mp4={mp4_size} bytes, cancel cleanup verified"


def run_peak_ram_stage() -> str:
    peak_bytes = _get_peak_working_set_bytes()
    peak_mib = peak_bytes / (1024.0 * 1024.0)
    limit_gib = MAX_PEAK_RAM_BYTES / (1024.0 * 1024.0 * 1024.0)
    _assert(
        peak_bytes < MAX_PEAK_RAM_BYTES,
        f"Peak working set {peak_mib:.1f} MiB exceeded {limit_gib:.1f} GiB limit",
    )
    return f"PeakWorkingSetSize = {peak_mib:.1f} MiB (< {limit_gib:.1f} GiB)"


def _run_stage(name: str, fn: Callable[[], str]) -> StageResult:
    t0 = time.monotonic()
    try:
        detail = fn()
        return StageResult(name=name, status="PASS", elapsed_s=time.monotonic() - t0, detail=detail)
    except SkipStage as exc:
        return StageResult(name=name, status="SKIP", elapsed_s=time.monotonic() - t0, detail=str(exc))
    except Exception as exc:
        tb = traceback.format_exc()
        return StageResult(name=name, status="FAIL", elapsed_s=time.monotonic() - t0, detail=f"{exc}\n{tb}")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="CI runner for Houdini Flipbook + FFmpeg tool.")
    parser.add_argument("--skip-hython", action="store_true", help="Skip headless hython stage.")
    parser.add_argument(
        "--generate-hip",
        action="store_true",
        help="Generate hip/test_scene.hipnc via hython and exit.",
    )
    parser.add_argument(
        "--ffmpeg-path",
        type=Path,
        default=None,
        help="Optional FFmpeg override passed via PDG_FFMPEG during this test run only.",
    )
    parser.add_argument(
        "--hython-only",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    saved_pdg = os.environ.get("PDG_FFMPEG")
    if args.ffmpeg_path is not None:
        os.environ["PDG_FFMPEG"] = str(args.ffmpeg_path)

    try:
        if args.generate_hip:
            if _import_hou() is not None:
                hip_path = generate_hip_scene(DEFAULT_HIP_PATH)
                print(f"[PASS] Generated {hip_path} ({hip_path.stat().st_size} bytes)")
                return 0
            hython_exe = _find_hython_exe()
            if hython_exe is None:
                print("[FAIL] hython.exe not found; cannot generate hip/test_scene.hipnc")
                return 1
            res = subprocess.run(
                [str(hython_exe), str(Path(__file__).resolve()), "--generate-hip"],
                shell=False,
            )
            return res.returncode

        if args.hython_only:
            result = _run_stage("hython", _run_hython_checks_in_process)
            print(f"[{result.status}] {result.name} ({result.elapsed_s:.2f}s) - {result.detail}")
            return 0 if result.status != "FAIL" else 1

        results = [
            _run_stage("unit", run_unit_stage),
            _run_stage("hython", lambda: run_hython_stage(args.skip_hython, args.ffmpeg_path)),
            _run_stage("offscreen_qt", run_offscreen_qt_stage),
            _run_stage("encode_e2e", run_encode_e2e_stage),
            _run_stage("peak_ram", run_peak_ram_stage),
        ]

        print("\n=== CI Summary ===")
        for r in results:
            print(f"[{r.status}] {r.name:<14} ({r.elapsed_s:.2f}s) {r.detail}")

        passed = sum(1 for r in results if r.status == "PASS")
        skipped = sum(1 for r in results if r.status == "SKIP")
        failed = sum(1 for r in results if r.status == "FAIL")
        print(f"Totals: {passed} PASS, {skipped} SKIP, {failed} FAIL")
        return 0 if failed == 0 else 1
    finally:
        if args.ffmpeg_path is not None:
            if saved_pdg is None:
                os.environ.pop("PDG_FFMPEG", None)
            else:
                os.environ["PDG_FFMPEG"] = saved_pdg


if __name__ == "__main__":
    raise SystemExit(main())
