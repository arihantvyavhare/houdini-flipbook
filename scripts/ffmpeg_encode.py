"""Qt-free FFmpeg discovery, H.264 encoder probing, command construction, and encoding.

Uses Python standard library only so it behaves identically in the UI, ``hython``, and CI.
"""

from __future__ import annotations

from collections import deque
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
from typing import Callable
import warnings as _py_warnings

ENCODER_PRIORITY: tuple[str, ...] = (
    "libx264",
    "libopenh264",
    "h264_nvenc",
    "h264_amf",
)

_ENCODER_LINE_RE = re.compile(r"^\s*[V.][F.][S.][X.][B.][D.]\s+(\S+)")
_FRAME_PROGRESS_RE = re.compile(r"frame=\s*(\d+)")
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_CREATE_NEW_PROCESS_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
_POPEN_CREATION_FLAGS = _CREATE_NO_WINDOW | _CREATE_NEW_PROCESS_GROUP
_STDERR_TAIL_LINES = 40


class FFmpegNotFoundError(RuntimeError):
    """Raised when no usable FFmpeg executable can be discovered."""


class EncodeError(RuntimeError):
    """Raised when encoder probing or MP4 encoding fails."""


class EncodeCancelledError(RuntimeError):
    """Raised when an active MP4 encode is cancelled by the caller."""


def _normalize_windows_path(value: Path | str) -> str:
    """Return an unquoted path string using Windows backslash separators."""
    raw = str(value).strip()
    if not raw:
        return ""
    return os.path.normpath(raw.replace("/", "\\"))


def _format_fps(fps: float) -> str:
    value = float(fps)
    if value.is_integer():
        return str(int(value))
    return f"{value:g}"


def _emit_warning(message: str, out_warnings: list[str] | None) -> None:
    if out_warnings is not None:
        out_warnings.append(message)
    _py_warnings.warn(message, RuntimeWarning, stacklevel=3)


def _strip_outer_quotes(raw: str) -> str:
    text = raw.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in {'"', "'"}:
        return text[1:-1].strip()
    return text


def _probe_executable(exe: Path, check_encoders: bool = True) -> tuple[bool, str]:
    """Verify ``exe`` runs cleanly via ``-version`` (and optionally ``-encoders``)."""
    flags_to_check = (["-hide_banner", "-version"],)
    if check_encoders:
        flags_to_check = (
            ["-hide_banner", "-version"],
            ["-hide_banner", "-encoders"],
        )

    for flags in flags_to_check:
        try:
            result = subprocess.run(
                [str(exe), *flags],
                shell=False,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                creationflags=_CREATE_NO_WINDOW,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return False, f"{flags[-1]} failed to execute: {exc}"
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip().splitlines()
            tail = detail[-1] if detail else f"exit code {result.returncode}"
            return False, f"{flags[-1]} exited with code {result.returncode}: {tail}"
    return True, ""


def _resolve_hfs_roots(hfs_hint: str | Path | None) -> list[Path]:
    roots: list[Path] = []
    seen: set[str] = set()

    def _add(raw: str | Path | None) -> None:
        if raw is None:
            return
        text = _strip_outer_quotes(str(raw))
        if not text:
            return
        key = os.path.normcase(os.path.normpath(text))
        if key not in seen:
            seen.add(key)
            roots.append(Path(text))

    _add(hfs_hint)
    _add(os.environ.get("HFS"))

    try:
        import hou  # type: ignore[import-not-found]

        _add(hou.getenv("HFS"))
    except Exception:
        pass

    return roots


def _resolve_pdg_ffmpeg(
    checked: list[str],
    collected_warnings: list[str],
    out_warnings: list[str] | None,
) -> Path | None:
    raw_env = os.environ.get("PDG_FFMPEG")
    if raw_env is None or not raw_env.strip():
        return None

    pdg_str = _strip_outer_quotes(raw_env)
    pdg_path = Path(pdg_str)

    if not pdg_path.exists():
        msg = f"PDG_FFMPEG is set to '{pdg_str}', but the path does not exist; falling back."
        checked.append(f"PDG_FFMPEG: {pdg_str} (missing)")
        collected_warnings.append(msg)
        _emit_warning(msg, out_warnings)
        return None

    candidates: list[Path]
    if pdg_path.is_dir():
        candidates = [
            pdg_path / name
            for name in ("ffmpeg.exe", "hffmpeg.exe", "ffmpeg", "hffmpeg")
            if (pdg_path / name).is_file()
        ]
        if not candidates:
            msg = (
                f"PDG_FFMPEG directory '{pdg_str}' does not contain ffmpeg.exe or hffmpeg.exe; "
                "falling back."
            )
            checked.append(f"PDG_FFMPEG: {pdg_str} (no ffmpeg executable in directory)")
            collected_warnings.append(msg)
            _emit_warning(msg, out_warnings)
            return None
    else:
        candidates = [pdg_path]

    errors: list[str] = []
    for candidate in candidates:
        checked.append(f"PDG_FFMPEG: {candidate}")
        ok, reason = _probe_executable(candidate, check_encoders=True)
        if ok:
            return candidate
        errors.append(f"{candidate} ({reason})")

    msg = f"PDG_FFMPEG executable is invalid or broken ({'; '.join(errors)}); falling back."
    collected_warnings.append(msg)
    _emit_warning(msg, out_warnings)
    return None


def discover_ffmpeg(
    hfs_hint: str | Path | None = None,
    warnings: list[str] | None = None,
) -> Path:
    """Discover a working FFmpeg executable.

    Strict discovery order:
      1. ``PDG_FFMPEG`` environment variable (file or directory).
      2. ``$HFS/bin/hffmpeg.exe`` (then ``ffmpeg.exe``) using ``hfs_hint``, ``HFS``, or ``hou.getenv('HFS')``.
      3. System ``PATH`` (``ffmpeg``, then ``hffmpeg``).

    If ``PDG_FFMPEG`` is set but invalid/broken, a clear warning is recorded in ``warnings``
    and emitted via :func:`warnings.warn` before falling through.
    """
    checked: list[str] = []
    collected_warnings: list[str] = []

    pdg_exe = _resolve_pdg_ffmpeg(checked, collected_warnings, warnings)
    if pdg_exe is not None:
        return pdg_exe

    for root in _resolve_hfs_roots(hfs_hint):
        bin_dir = root / "bin"
        for exe_name in ("hffmpeg.exe", "ffmpeg.exe"):
            candidate = bin_dir / exe_name
            checked.append(f"HFS: {candidate}")
            if not candidate.is_file():
                continue
            ok, reason = _probe_executable(candidate, check_encoders=True)
            if ok:
                return candidate
            msg = f"Skipping broken HFS FFmpeg '{candidate}': {reason}"
            collected_warnings.append(msg)
            _emit_warning(msg, warnings)

    for exe_name in ("ffmpeg", "hffmpeg"):
        found = shutil.which(exe_name)
        if not found:
            checked.append(f"PATH: {exe_name} (not found)")
            continue
        candidate = Path(found)
        checked.append(f"PATH: {candidate}")
        ok, reason = _probe_executable(candidate, check_encoders=True)
        if ok:
            return candidate
        msg = f"Skipping broken PATH FFmpeg '{candidate}': {reason}"
        collected_warnings.append(msg)
        _emit_warning(msg, warnings)

    details = [
        "No working FFmpeg executable found.",
        "Checked locations:",
        *[f"  - {entry}" for entry in checked],
    ]
    if collected_warnings:
        details.append("Warnings:")
        details.extend(f"  - {entry}" for entry in collected_warnings)
    details.append(
        "Set PDG_FFMPEG to a valid ffmpeg.exe/hffmpeg.exe or ensure Houdini/FFmpeg is available. "
        "JPG sequence capture and playback continue to work without FFmpeg."
    )
    raise FFmpegNotFoundError("\n".join(details))


def probe_h264_encoder(ffmpeg_exe: Path | str) -> str:
    """Probe ``ffmpeg_exe -hide_banner -encoders`` and return the preferred H.264 encoder."""
    exe = Path(ffmpeg_exe)
    try:
        result = subprocess.run(
            [str(exe), "-hide_banner", "-encoders"],
            shell=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            creationflags=_CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise EncodeError(f"Failed to probe encoders using '{exe}': {exc}") from exc

    if result.returncode != 0:
        stderr_tail = (result.stderr or "").strip()[-400:]
        raise EncodeError(
            f"FFmpeg encoder probe failed with exit code {result.returncode} "
            f"for '{exe}': {stderr_tail}"
        )

    available: set[str] = set()
    for line in (result.stdout or "").splitlines():
        match = _ENCODER_LINE_RE.match(line)
        if match:
            available.add(match.group(1))

    for candidate in ENCODER_PRIORITY:
        if candidate in available:
            return candidate

    raise EncodeError(
        f"No supported H.264 encoder found in '{exe}'. "
        f"Tried priority order: {', '.join(ENCODER_PRIORITY)}."
    )


def build_encode_command(
    ffmpeg_exe: Path | str,
    input_pattern: str,
    output_mp4: Path | str,
    fps: float,
    start_number: int,
    encoder: str,
) -> list[str]:
    """Build an unquoted ``list[str]`` FFmpeg command suitable for ``shell=False``."""
    if isinstance(fps, bool) or not isinstance(fps, (int, float)) or not math.isfinite(fps) or fps <= 0:
        raise EncodeError(f"fps must be finite and > 0, got {fps!r}.")
    if not isinstance(start_number, int) or isinstance(start_number, bool):
        raise EncodeError(f"start_number must be an integer, got {start_number!r}.")
    if not encoder or not str(encoder).strip():
        raise EncodeError("encoder must be a non-empty string.")

    exe_str = _normalize_windows_path(ffmpeg_exe)
    pattern_str = _normalize_windows_path(input_pattern)
    output_str = _normalize_windows_path(output_mp4)
    if not exe_str:
        raise EncodeError("ffmpeg_exe must not be empty.")
    if not pattern_str:
        raise EncodeError("input_pattern must not be empty.")
    if not output_str:
        raise EncodeError("output_mp4 must not be empty.")

    cmd = [
        exe_str,
        "-y",
        "-hide_banner",
        "-framerate",
        _format_fps(fps),
        "-start_number",
        str(start_number),
        "-i",
        pattern_str,
        "-an",
        "-c:v",
        encoder.strip(),
    ]

    if encoder.strip() == "libx264":
        cmd.extend(["-crf", "20", "-preset", "veryfast"])
    else:
        cmd.extend(["-b:v", "4M"])

    cmd.extend(
        [
            "-vf",
            "pad=ceil(iw/2)*2:ceil(ih/2)*2",
            "-pix_fmt",
            "yuv420p",
            "-color_range",
            "tv",
            "-movflags",
            "+faststart",
            output_str,
        ]
    )
    return cmd


def _kill_process_tree(pid: int) -> None:
    """Best-effort Windows process-tree kill so child processes release pipes."""
    if os.name != "nt" or pid <= 0:
        return
    try:
        subprocess.run(
            ["taskkill", "/T", "/F", "/PID", str(int(pid))],
            shell=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=2.0,
            creationflags=_CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        pass


class EncodeController:
    """Thread-safe cancellation controller managing the active FFmpeg subprocess."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.cancel_event = threading.Event()
        self._proc: subprocess.Popen[str] | None = None

    def is_cancelled(self) -> bool:
        """Return True if cancellation has been requested."""
        return self.cancel_event.is_set()

    def active_pid(self) -> int | None:
        """Return the active subprocess PID if running, else None."""
        with self._lock:
            proc = self._proc
            if proc is None or proc.poll() is not None:
                return None
            return proc.pid

    def reset(self) -> None:
        """Reset cancellation state for reuse when no process is active."""
        with self._lock:
            self.cancel_event.clear()
            if self._proc is not None and self._proc.poll() is not None:
                self._proc = None

    def attach_process(self, proc: subprocess.Popen[str]) -> None:
        """Register the active FFmpeg process; terminate immediately if already cancelled."""
        should_cancel = False
        with self._lock:
            self._proc = proc
            if self.cancel_event.is_set():
                should_cancel = True
        if should_cancel:
            self.cancel()

    def detach_process(self, proc: subprocess.Popen[str] | None = None) -> None:
        """Clear the registered process handle."""
        with self._lock:
            if proc is None or self._proc is proc:
                self._proc = None

    def cancel(self, timeout: float = 2.0) -> None:
        """Signal cancellation and reap the active process: terminate -> wait -> kill -> reap."""
        self.cancel_event.set()
        with self._lock:
            proc = self._proc

        if proc is None:
            return

        if proc.poll() is not None:
            return

        try:
            proc.terminate()
        except OSError:
            pass

        try:
            proc.wait(timeout=max(0.0, float(timeout)))
            return
        except subprocess.TimeoutExpired:
            pass

        # Escalate to killing the process tree (Windows) + direct kill, then reap.
        _kill_process_tree(proc.pid)
        try:
            proc.kill()
        except OSError:
            pass

        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            pass


def _remove_partial_file(path: Path, retries: int = 6, delay_s: float = 0.05) -> None:
    """Delete a partial output file, retrying briefly on Windows file-lock lag."""
    for attempt in range(max(1, retries)):
        try:
            path.unlink(missing_ok=True)
            return
        except OSError:
            if attempt + 1 < retries:
                import time

                time.sleep(delay_s)


def _reap_process(
    proc: subprocess.Popen[str],
    controller: EncodeController | None = None,
    timeout: float = 2.0,
) -> int:
    """Ensure ``proc`` exits and is reaped without hanging indefinitely."""
    if proc.poll() is not None:
        return int(proc.returncode)

    if controller is not None and controller.is_cancelled():
        controller.cancel(timeout=timeout)
        rc = proc.poll()
        if rc is not None:
            return int(rc)

    try:
        return int(proc.wait(timeout=max(0.1, float(timeout))))
    except subprocess.TimeoutExpired:
        pass

    try:
        proc.terminate()
        return int(proc.wait(timeout=max(0.1, float(timeout))))
    except (OSError, subprocess.TimeoutExpired):
        pass

    _kill_process_tree(proc.pid)
    try:
        proc.kill()
    except OSError:
        pass

    try:
        return int(proc.wait(timeout=2.0))
    except subprocess.TimeoutExpired:
        return -1


def encode_mp4(
    ffmpeg_exe: Path | str,
    input_pattern: str,
    output_mp4: Path | str,
    fps: float,
    start_number: int,
    encoder: str | None = None,
    on_progress: Callable[[int], None] | None = None,
    controller: EncodeController | None = None,
) -> Path:
    """Encode an image sequence into an H.264 MP4 using ``subprocess.Popen(shell=False)``."""
    output_path = Path(output_mp4)
    if controller is not None and controller.is_cancelled():
        _remove_partial_file(output_path)
        raise EncodeCancelledError("MP4 encode cancelled before start.")

    selected_encoder = encoder.strip() if encoder is not None else probe_h264_encoder(ffmpeg_exe)
    cmd = build_encode_command(
        ffmpeg_exe=ffmpeg_exe,
        input_pattern=input_pattern,
        output_mp4=output_path,
        fps=fps,
        start_number=start_number,
        encoder=selected_encoder,
    )

    output_path.parent.mkdir(parents=True, exist_ok=True)

    stderr_tail: deque[str] = deque(maxlen=_STDERR_TAIL_LINES)
    proc: subprocess.Popen[str] | None = None

    try:
        # stdout=DEVNULL avoids an extra drain thread and stdout pipe-deadlock on cancel.
        proc = subprocess.Popen(
            cmd,
            shell=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=_POPEN_CREATION_FLAGS,
        )
    except OSError as exc:
        _remove_partial_file(output_path)
        raise EncodeError(f"Failed to launch FFmpeg '{cmd[0]}': {exc}") from exc

    if controller is not None:
        controller.attach_process(proc)

    returncode = -1
    try:
        if controller is not None and controller.is_cancelled():
            controller.cancel()
        elif proc.stderr is not None:
            for line in proc.stderr:
                stripped = line.strip()
                if stripped:
                    stderr_tail.append(stripped)
                if controller is not None and controller.is_cancelled():
                    controller.cancel()
                    break
                if on_progress is not None:
                    match = _FRAME_PROGRESS_RE.search(line)
                    if match:
                        on_progress(int(match.group(1)))
                if controller is not None and controller.is_cancelled():
                    controller.cancel()
                    break

        returncode = _reap_process(proc, controller=controller, timeout=2.0)
    except Exception:
        if controller is not None:
            controller.cancel(timeout=2.0)
        _reap_process(proc, controller=controller, timeout=2.0)
        _remove_partial_file(output_path)
        raise
    finally:
        if controller is not None:
            controller.detach_process(proc)
        if proc.stderr is not None:
            try:
                proc.stderr.close()
            except (OSError, ValueError):
                pass

    if controller is not None and controller.is_cancelled():
        _remove_partial_file(output_path)
        raise EncodeCancelledError("MP4 encode was cancelled.")

    if returncode != 0:
        _remove_partial_file(output_path)
        tail_text = "\n".join(stderr_tail) if stderr_tail else "(no stderr output)"
        raise EncodeError(
            f"FFmpeg encode failed (exit code {returncode}, encoder={selected_encoder}).\n"
            f"Stderr tail:\n{tail_text}"
        )

    if not output_path.is_file() or output_path.stat().st_size == 0:
        _remove_partial_file(output_path)
        raise EncodeError(f"FFmpeg reported success but produced an empty/missing file: {output_path}")

    return output_path
