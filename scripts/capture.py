"""Flipbook capture validation, frame pattern helpers, Qt overlay, and staging cleanup.

Designed to be importable in plain Python and offscreen Qt without ``hou`` installed;
both ``hou`` and Qt bindings are imported lazily inside the functions that need them.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
import os
from pathlib import Path
import re
import shutil
import tempfile
import threading
from typing import Any


class CaptureError(RuntimeError):
    """Raised when flipbook capture configuration or execution fails."""


@dataclass
class CaptureConfig:
    """Configuration for a single flipbook capture run."""

    start_frame: int
    end_frame: int
    step: int = 1
    width: int = 1280
    height: int = 720
    fps: float = 24.0
    output_path: Path = Path("previs/flipbook.mp4")
    output_format: str = "mp4"
    frame_overlay: bool = False
    camera_path: str | None = None


_VALID_FORMATS = frozenset({"mp4", "jpg"})
_TOKEN_SUFFIX_RE = re.compile(r"(?:\.\$F\d+|\.%0?\d*d)$", re.IGNORECASE)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _normalize_windows_path(value: Path | str) -> str:
    """Return an unquoted path using Windows backslash separators."""
    raw = str(value).strip()
    if not raw:
        return ""
    return os.path.normpath(raw.replace("/", "\\"))


def validate_hipnc(hip_path: Path | str) -> Path:
    """Validate that ``hip_path`` uses the Houdini Apprentice ``.hipnc`` extension.

    Does not require the file to exist on disk.
    """
    path = Path(hip_path)
    if not str(path).strip():
        raise CaptureError("Houdini scene path must not be empty.")
    if path.suffix.lower() != ".hipnc":
        raise CaptureError(
            f"Only Houdini Apprentice '.hipnc' scenes are supported, got: {path}"
        )
    return path


def validate_config(cfg: CaptureConfig) -> None:
    """Validate a :class:`CaptureConfig` instance, raising :class:`CaptureError` on invalid values."""
    if not isinstance(cfg, CaptureConfig):
        raise CaptureError(f"Expected CaptureConfig, got {type(cfg).__name__}.")

    if not _is_int(cfg.start_frame) or not _is_int(cfg.end_frame):
        raise CaptureError("start_frame and end_frame must be integers.")
    if cfg.start_frame > cfg.end_frame:
        raise CaptureError(
            f"Invalid frame range: start_frame ({cfg.start_frame}) > end_frame ({cfg.end_frame})."
        )

    if not _is_int(cfg.step) or cfg.step < 1:
        raise CaptureError(f"step must be an integer >= 1, got {cfg.step!r}.")

    if not _is_int(cfg.width) or cfg.width < 1:
        raise CaptureError(f"width must be a positive integer >= 1, got {cfg.width!r}.")
    if not _is_int(cfg.height) or cfg.height < 1:
        raise CaptureError(f"height must be a positive integer >= 1, got {cfg.height!r}.")

    if isinstance(cfg.fps, bool) or not isinstance(cfg.fps, (int, float)):
        raise CaptureError(f"fps must be a positive number, got {cfg.fps!r}.")
    if not math.isfinite(cfg.fps) or cfg.fps <= 0:
        raise CaptureError(f"fps must be finite and > 0, got {cfg.fps!r}.")

    if not isinstance(cfg.output_format, str) or cfg.output_format not in _VALID_FORMATS:
        raise CaptureError(
            f"output_format must be one of {sorted(_VALID_FORMATS)}, got {cfg.output_format!r}."
        )

    if cfg.output_path is None or not str(cfg.output_path).strip():
        raise CaptureError("output_path must not be empty.")

    if cfg.camera_path is not None and (
        not isinstance(cfg.camera_path, str) or not cfg.camera_path.strip()
    ):
        raise CaptureError("camera_path must be a non-empty node path or None.")


def _validate_stem(stem: str) -> str:
    cleaned = stem.strip()
    if not cleaned:
        raise CaptureError("Frame filename stem must not be empty.")
    if any(sep in cleaned for sep in ("/", "\\")):
        raise CaptureError(f"Frame filename stem must not contain path separators: {stem!r}")
    return cleaned


def build_frame_patterns(output_dir: Path | str, stem: str = "frame") -> tuple[str, str]:
    """Build unquoted Windows backslash frame patterns.

    Returns ``(houdini_$F4_pattern, ffmpeg_%04d_pattern)``.
    """
    clean_stem = _validate_stem(stem)
    norm_dir = _normalize_windows_path(output_dir)
    if not norm_dir:
        raise CaptureError("output_dir must not be empty.")
    base = norm_dir if norm_dir.endswith("\\") else f"{norm_dir}\\"
    return (f"{base}{clean_stem}.$F4.jpg", f"{base}{clean_stem}.%04d.jpg")


def expected_frame_paths(
    output_dir: Path | str,
    start: int,
    end: int,
    step: int = 1,
    stem: str = "frame",
) -> list[Path]:
    """Return the expected JPG frame file paths for the given range and step."""
    if not _is_int(start) or not _is_int(end):
        raise CaptureError("start and end must be integers.")
    if start > end:
        raise CaptureError(f"Invalid frame range: start ({start}) > end ({end}).")
    if not _is_int(step) or step < 1:
        raise CaptureError(f"step must be an integer >= 1, got {step!r}.")

    clean_stem = _validate_stem(stem)
    out_dir = Path(output_dir)
    return [out_dir / f"{clean_stem}.{frame:04d}.jpg" for frame in range(start, end + 1, step)]


def _load_qt_core_gui() -> tuple[Any, Any, str]:
    """Lazy-load QtCore and QtGui in strict order: hutil.Qt -> PySide6 -> PySide2."""
    errors: list[str] = []
    for name in ("hutil.Qt", "PySide6", "PySide2"):
        try:
            if name == "hutil.Qt":
                from hutil.Qt import QtCore, QtGui  # type: ignore[import-not-found]
            elif name == "PySide6":
                from PySide6 import QtCore, QtGui  # type: ignore[import-not-found]
            else:
                from PySide2 import QtCore, QtGui  # type: ignore[import-not-found]
            return QtCore, QtGui, name
        except Exception as exc:  # pragma: no cover - depends on environment
            errors.append(f"{name}: {exc}")
    raise CaptureError(
        "No supported Qt binding found for frame overlay (tried hutil.Qt, PySide6, PySide2). "
        + "; ".join(errors)
    )


def _qt_enum(owner: Any, group_name: str, member_name: str) -> Any:
    """Resolve PySide6 scoped enums and PySide2 flat enums uniformly."""
    group = getattr(owner, group_name, None)
    if group is not None and hasattr(group, member_name):
        return getattr(group, member_name)
    return getattr(owner, member_name)


def apply_frame_overlay(
    frame_paths: list[Path],
    start_frame: int,
    step: int = 1,
) -> None:
    """Bake a small top-left white monospace frame-number pill onto each JPG via Qt QPainter."""
    if not _is_int(start_frame):
        raise CaptureError(f"start_frame must be an integer, got {start_frame!r}.")
    if not _is_int(step) or step < 1:
        raise CaptureError(f"step must be an integer >= 1, got {step!r}.")
    if not frame_paths:
        return

    QtCore, QtGui, _binding = _load_qt_core_gui()
    Qt = QtCore.Qt
    QColor = QtGui.QColor
    QFont = QtGui.QFont
    QFontMetrics = QtGui.QFontMetrics
    QImage = QtGui.QImage
    QPainter = QtGui.QPainter

    antialias = _qt_enum(QPainter, "RenderHint", "Antialiasing")
    text_antialias = _qt_enum(QPainter, "RenderHint", "TextAntialiasing")
    no_pen = _qt_enum(Qt, "PenStyle", "NoPen")
    align_center = _qt_enum(Qt, "AlignmentFlag", "AlignCenter")
    monospace_hint = _qt_enum(QFont, "StyleHint", "Monospace")
    bold_weight = _qt_enum(QFont, "Weight", "Bold")
    argb32 = _qt_enum(QImage, "Format", "Format_ARGB32")

    for index, raw_path in enumerate(frame_paths):
        path = Path(raw_path)
        if not path.is_file():
            raise CaptureError(f"Frame file does not exist for overlay: {path}")

        image = QImage(str(path))
        if image.isNull():
            raise CaptureError(f"Failed to load frame image for overlay: {path}")

        if image.format() != argb32:
            image = image.convertToFormat(argb32)

        frame_num = start_frame + (index * step)
        label = f"{frame_num:04d}"

        img_w = image.width()
        img_h = image.height()
        margin = max(2, min(12, min(img_w, img_h) // 48))
        pixel_size = max(10, min(20, min(img_w, img_h) // 36))

        font = QFont("Consolas")
        font.setStyleHint(monospace_hint)
        font.setWeight(bold_weight)
        font.setPixelSize(pixel_size)

        metrics = QFontMetrics(font)
        if hasattr(metrics, "horizontalAdvance"):
            text_w = metrics.horizontalAdvance(label)
        else:  # pragma: no cover - PySide2 fallback
            text_w = metrics.width(label)
        text_h = metrics.height()

        pad_x = max(4, pixel_size // 2)
        pad_y = max(2, pixel_size // 4)
        pill_w = min(img_w - margin, text_w + (pad_x * 2))
        pill_h = min(img_h - margin, text_h + (pad_y * 2))
        pill_rect = QtCore.QRectF(float(margin), float(margin), float(pill_w), float(pill_h))
        radius = min(6.0, pill_h * 0.35)

        painter = QPainter(image)
        try:
            painter.setRenderHint(antialias, True)
            painter.setRenderHint(text_antialias, True)
            painter.setFont(font)
            painter.setPen(no_pen)
            painter.setBrush(QColor(0, 0, 0, 190))
            painter.drawRoundedRect(pill_rect, radius, radius)
            painter.setPen(QColor(255, 255, 255, 255))
            painter.drawText(pill_rect, align_center, label)
        finally:
            painter.end()

        if not image.save(str(path), "JPG", 95):
            raise CaptureError(f"Failed to save overlaid frame image: {path}")


def _resolve_capture_target(
    cfg: CaptureConfig,
    staging_dir: Path | None,
) -> tuple[Path, str, bool]:
    """Return ``(target_dir, stem, created_staging)`` for capture output."""
    if cfg.output_format == "mp4":
        if staging_dir is not None:
            target = Path(staging_dir)
            target.mkdir(parents=True, exist_ok=True)
            return target, "frame", False
        target = Path(tempfile.mkdtemp(prefix="antigravity_flipbook_"))
        return target, "frame", True

    out_path = Path(cfg.output_path)
    if out_path.suffix.lower() in {".jpg", ".jpeg"}:
        target = out_path.parent if str(out_path.parent) else Path(".")
        stem = _TOKEN_SUFFIX_RE.sub("", out_path.stem) or "frame"
    else:
        target = out_path
        stem = "frame"
    target.mkdir(parents=True, exist_ok=True)
    return target, stem, False


def capture_frames(
    cfg: CaptureConfig,
    staging_dir: Path | None = None,
    cancel_event: threading.Event | None = None,
) -> list[Path]:
    """Capture JPG frames using ``SceneViewer.flipbook()`` with MPlay disabled.

    Supported exclusively inside ``happrentice.exe`` with UI available. Raises
    :class:`CaptureError` in headless ``hython`` or outside Houdini (no
    ``/out/opengl`` ROP fallback, no MPlay).
    """
    validate_config(cfg)

    if cancel_event is not None and cancel_event.is_set():
        raise CaptureError("Flipbook capture cancelled before start.")

    try:
        import hou  # type: ignore[import-not-found]
    except ImportError as exc:
        raise CaptureError(
            "SceneViewer.flipbook() requires happrentice.exe with UI available "
            "(the 'hou' module is not importable here; no /out/opengl ROP fallback)."
        ) from exc

    if not hou.isUIAvailable():
        raise CaptureError(
            "SceneViewer.flipbook() requires happrentice.exe with UI available "
            "(hou.isUIAvailable() is False in headless hython; no /out/opengl ROP fallback, no MPlay)."
        )

    viewer = hou.ui.paneTabOfType(hou.paneTabType.SceneViewer)
    if viewer is None:
        raise CaptureError(
            "No open SceneViewer pane found. Open a Scene View in happrentice.exe before capturing."
        )

    target_dir, stem, created_staging = _resolve_capture_target(cfg, staging_dir)
    houdini_pattern, _ffmpeg_pattern = build_frame_patterns(target_dir, stem=stem)

    viewport = viewer.curViewport()
    previous_camera = None
    camera_changed = False

    try:
        if cfg.camera_path is not None:
            cam_node = hou.node(cfg.camera_path)
            if cam_node is None:
                raise CaptureError(f"Camera node not found: {cfg.camera_path}")
            previous_camera = viewport.camera()
            viewport.setCamera(cam_node)
            camera_changed = True

        settings = viewer.flipbookSettings().stash()
        settings.outputToMPlay(False)
        settings.output(houdini_pattern)
        settings.frameRange((int(cfg.start_frame), int(cfg.end_frame)))
        settings.frameIncrement(int(cfg.step))
        settings.useResolution(True)
        settings.resolution((int(cfg.width), int(cfg.height)))

        viewer.flipbook(viewport, settings)

        if cancel_event is not None and cancel_event.is_set():
            raise CaptureError("Flipbook capture cancelled.")

        paths = expected_frame_paths(
            target_dir,
            cfg.start_frame,
            cfg.end_frame,
            cfg.step,
            stem=stem,
        )
        missing = [p for p in paths if not p.is_file()]
        if missing:
            raise CaptureError(
                f"Flipbook capture did not produce all expected frames "
                f"({len(paths) - len(missing)}/{len(paths)} found in {target_dir}). "
                f"First missing: {missing[0]}"
            )

        if cfg.frame_overlay:
            apply_frame_overlay(paths, cfg.start_frame, cfg.step)

        return paths
    except Exception:
        if created_staging:
            cleanup_staging(target_dir)
        raise
    finally:
        if camera_changed:
            try:
                viewport.setCamera(previous_camera)
            except Exception:
                pass


def cleanup_staging(staging_dir: Path | None) -> None:
    """Safely remove a temporary staging directory if it exists."""
    if staging_dir is None:
        return
    path = Path(staging_dir)
    if not path.exists():
        return
    try:
        shutil.rmtree(path)
    except FileNotFoundError:
        return
