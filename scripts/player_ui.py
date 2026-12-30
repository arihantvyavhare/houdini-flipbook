"""Minimal dark-gray flipbook player and MP4 encode UI for Houdini Apprentice.

Supports Qt bindings in strict detection order:
    1. hutil.Qt
    2. PySide6
    3. PySide2

Playback reads frames through a bounded CPU-RAM LRU QImage cache (default
512 MiB) with disk fallback; only the active displayed frame is converted to a
QPixmap inside FrameViewport.
"""

from __future__ import annotations

from collections import OrderedDict
import math
import os
from pathlib import Path
import re
import sys
import tempfile
import threading
from typing import Any

# Ensure repo root is importable when this file is loaded standalone or from a shelf.
_SCRIPT_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _SCRIPT_DIR.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

try:
    from scripts import capture as _capture
    from scripts import ffmpeg_encode as _ffmpeg_encode
except ImportError:
    import capture as _capture  # type: ignore[no-redef]
    import ffmpeg_encode as _ffmpeg_encode  # type: ignore[no-redef]

DEFAULT_CACHE_BYTES: int = 512 * 1024 * 1024
DEFAULT_WIDTH: int = 1280
DEFAULT_HEIGHT: int = 720
DEFAULT_FPS: float = 24.0
DEFAULT_START_FRAME: int = 1
DEFAULT_END_FRAME: int = 15

MIN_ZOOM: float = 0.05
MIN_FIT_ZOOM: float = 1e-4
MAX_ZOOM: float = 32.0
ZOOM_STEP: float = 1.15

STYLESHEET: str = """
QMainWindow, QWidget {
    background-color: #2b2b2b;
    color: #e0e0e0;
    font-family: "Segoe UI", "Helvetica Neue", Arial, sans-serif;
    font-size: 9pt;
}

QFrame#ControlBar {
    background-color: #2f2f2f;
    border-top: 1px solid #3c3c3c;
}

QFrame#StatusBarFrame {
    background-color: #262626;
    border-top: 1px solid #3c3c3c;
}

QFrame#Divider {
    background-color: #444444;
    max-width: 1px;
    min-width: 1px;
    margin: 2px 4px;
}

QLabel {
    background-color: transparent;
    color: #d4d4d4;
}

QLabel#FrameReadout {
    color: #e8e8e8;
    font-family: "Consolas", "Courier New", monospace;
    font-size: 9pt;
    padding: 0 6px;
}

QLabel#StatusLabel {
    color: #cfcfcf;
    font-size: 8.5pt;
}

QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox {
    background-color: #3c3c3c;
    color: #e0e0e0;
    border: 1px solid #4d4d4d;
    border-radius: 3px;
    padding: 3px 6px;
    selection-background-color: #4a7fb5;
    selection-color: #ffffff;
}

QLineEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus, QComboBox:focus {
    border: 1px solid #4a7fb5;
}

QLineEdit:disabled, QSpinBox:disabled, QDoubleSpinBox:disabled, QComboBox:disabled {
    background-color: #323232;
    color: #7a7a7a;
    border-color: #3e3e3e;
}

QComboBox QAbstractItemView {
    background-color: #3c3c3c;
    color: #e0e0e0;
    border: 1px solid #4d4d4d;
    selection-background-color: #4a7fb5;
}

QPushButton {
    background-color: #3c3c3c;
    color: #e0e0e0;
    border: 1px solid #505050;
    border-radius: 3px;
    padding: 4px 10px;
    min-height: 18px;
}

QPushButton:hover {
    background-color: #4a4a4a;
    border-color: #606060;
}

QPushButton:pressed {
    background-color: #323232;
}

QPushButton:disabled {
    background-color: #313131;
    color: #6f6f6f;
    border-color: #3d3d3d;
}

QPushButton#PrimaryButton {
    background-color: #4a7fb5;
    border: 1px solid #5a90c7;
    color: #ffffff;
    font-weight: 600;
}

QPushButton#PrimaryButton:hover {
    background-color: #5a90c7;
}

QPushButton#PrimaryButton:pressed {
    background-color: #3d6b99;
}

QPushButton#PrimaryButton:disabled {
    background-color: #3a4f63;
    border-color: #425970;
    color: #9ab0c4;
}

QPushButton#CancelButton:enabled {
    background-color: #6e3b3b;
    border: 1px solid #8a4c4c;
    color: #f4e4e4;
}

QPushButton#CancelButton:enabled:hover {
    background-color: #824545;
}

QCheckBox {
    spacing: 5px;
    color: #d8d8d8;
    background-color: transparent;
}

QCheckBox::indicator:unchecked {
    width: 13px;
    height: 13px;
    border-radius: 2px;
    border: 1px solid #686868;
    background-color: #3c3c3c;
}

QSlider::groove:horizontal {
    height: 4px;
    background-color: #1e1e1e;
    border-radius: 2px;
}

QSlider::sub-page:horizontal {
    background-color: #4a7fb5;
    border-radius: 2px;
}

QSlider::handle:horizontal {
    width: 12px;
    height: 12px;
    margin: -4px 0;
    border-radius: 6px;
    background-color: #d8d8d8;
    border: 1px solid #4a7fb5;
}

QSlider::handle:horizontal:hover {
    background-color: #ffffff;
}

QSlider::handle:horizontal:disabled {
    background-color: #5a5a5a;
    border-color: #4a4a4a;
}

QProgressBar {
    background-color: #1e1e1e;
    border: 1px solid #3c3c3c;
    border-radius: 2px;
    height: 12px;
    text-align: center;
    color: #e0e0e0;
    font-size: 7.5pt;
}

QProgressBar::chunk {
    background-color: #4a7fb5;
    border-radius: 1px;
}
"""


def load_qt() -> tuple[Any, Any, Any, str]:
    """Load Qt modules in strict order: hutil.Qt -> PySide6 -> PySide2."""
    errors: list[str] = []

    try:
        from hutil.Qt import QtCore, QtGui, QtWidgets  # type: ignore[import-not-found]

        return QtCore, QtGui, QtWidgets, "hutil.Qt"
    except Exception as exc:
        errors.append(f"hutil.Qt: {exc}")

    try:
        from PySide6 import QtCore, QtGui, QtWidgets  # type: ignore[import-not-found]

        return QtCore, QtGui, QtWidgets, "PySide6"
    except Exception as exc:
        errors.append(f"PySide6: {exc}")

    try:
        from PySide2 import QtCore, QtGui, QtWidgets  # type: ignore[import-not-found]

        return QtCore, QtGui, QtWidgets, "PySide2"
    except Exception as exc:
        errors.append(f"PySide2: {exc}")

    raise ImportError(
        "No compatible Qt binding found (checked hutil.Qt, PySide6, PySide2): "
        + "; ".join(errors)
    )


def _qt_enum(enum_owner: Any, group_name: str, member_name: str) -> Any:
    """Resolve scoped Qt6 enums with fallback to unscoped Qt5 attributes."""
    group = getattr(enum_owner, group_name, None)
    if group is not None and hasattr(group, member_name):
        return getattr(group, member_name)
    return getattr(enum_owner, member_name)


def _event_pos_f(event: Any, qt_core: Any) -> Any:
    """Return event position as QPointF across PySide6 and PySide2."""
    if hasattr(event, "position"):
        return event.position()
    if hasattr(event, "posF"):
        return qt_core.QPointF(event.posF())
    return qt_core.QPointF(event.pos())


def _exec_obj(obj: Any) -> int:
    """Execute a QApplication or QDialog across PySide6 and PySide2."""
    if hasattr(obj, "exec"):
        return int(obj.exec())
    return int(obj.exec_())


def _image_byte_size(image: Any) -> int:
    """Return CPU RAM byte size for a QImage across Qt5 and Qt6."""
    if hasattr(image, "sizeInBytes"):
        return int(image.sizeInBytes())
    return int(image.byteCount())


def _normalize_cache_key(path: Path | str) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def _infer_sequence_pattern(frame_path: Path) -> tuple[str, int]:
    """Infer an FFmpeg %0Nd pattern and starting frame number from a frame path."""
    name = frame_path.name
    match = re.match(r"^(.*?)(\d+)(\.[^.]+)$", name)
    if match:
        prefix, digits, suffix = match.groups()
        width = len(digits)
        pattern_name = f"{prefix}%0{width}d{suffix}"
        full_pattern = os.path.normpath(str(frame_path.parent / pattern_name)).replace("/", "\\")
        return full_pattern, int(digits)
    _, ffmpeg_pattern = _capture.build_frame_patterns(frame_path.parent)
    return ffmpeg_pattern, 1


def _parse_frame_number(frame_path: Path, fallback: int) -> int:
    match = re.search(r"(\d+)(?=\.[^.]+$)", frame_path.name)
    if match:
        return int(match.group(1))
    return fallback


# Attempt Qt load at module import so Qt subclasses are available directly when Qt exists.
try:
    QtCore, QtGui, QtWidgets, QT_BINDING = load_qt()
    _QT_IMPORT_ERROR: ImportError | None = None
except ImportError as _exc:
    QtCore = None
    QtGui = None
    QtWidgets = None
    QT_BINDING = ""
    _QT_IMPORT_ERROR = _exc


def _require_qt() -> tuple[Any, Any, Any, str]:
    global QtCore, QtGui, QtWidgets, QT_BINDING, _QT_IMPORT_ERROR
    if QtCore is None or QtGui is None or QtWidgets is None:
        QtCore, QtGui, QtWidgets, QT_BINDING = load_qt()
        _QT_IMPORT_ERROR = None
    return QtCore, QtGui, QtWidgets, QT_BINDING


class FrameCache:
    """Bounded CPU-RAM LRU cache of QImage frames with disk fallback."""

    def __init__(self, max_bytes: int = DEFAULT_CACHE_BYTES) -> None:
        if max_bytes < 0:
            raise ValueError(f"max_bytes must be >= 0, got {max_bytes}")
        self._max_bytes: int = int(max_bytes)
        self._current_bytes: int = 0
        self._cache: OrderedDict[str, Any] = OrderedDict()
        self._entry_bytes: dict[str, int] = {}
        self._lock = threading.RLock()

    @property
    def max_bytes(self) -> int:
        return self._max_bytes

    @max_bytes.setter
    def max_bytes(self, value: int) -> None:
        if value < 0:
            raise ValueError(f"max_bytes must be >= 0, got {value}")
        with self._lock:
            self._max_bytes = int(value)
            self.evict_to_fit()

    @property
    def current_bytes(self) -> int:
        with self._lock:
            return self._current_bytes

    @property
    def cached_count(self) -> int:
        with self._lock:
            return len(self._cache)

    def contains(self, path: Path | str) -> bool:
        key = _normalize_cache_key(path)
        with self._lock:
            return key in self._cache

    def clear(self) -> None:
        with self._lock:
            self._cache.clear()
            self._entry_bytes.clear()
            self._current_bytes = 0

    def evict_to_fit(self) -> None:
        with self._lock:
            while self._current_bytes > self._max_bytes and self._cache:
                old_key, _ = self._cache.popitem(last=False)
                self._current_bytes -= self._entry_bytes.pop(old_key, 0)

    def put(self, path: Path | str, image: Any) -> None:
        if image is None or image.isNull():
            return
        size = _image_byte_size(image)
        key = _normalize_cache_key(path)
        with self._lock:
            if key in self._cache:
                self._current_bytes -= self._entry_bytes.pop(key, 0)
                self._cache.pop(key, None)
            if size > self._max_bytes:
                # Single frame exceeds budget; keep cache strictly bounded.
                return
            self._cache[key] = image
            self._entry_bytes[key] = size
            self._current_bytes += size
            self._cache.move_to_end(key, last=True)
            self.evict_to_fit()

    def get(self, path: Path | str) -> Any:
        qt_core, qt_gui, _, _ = _require_qt()
        _ = qt_core
        frame_path = Path(path)
        key = _normalize_cache_key(frame_path)
        with self._lock:
            if key in self._cache:
                self._cache.move_to_end(key, last=True)
                return self._cache[key]

        if not frame_path.exists():
            raise FileNotFoundError(f"Frame file not found: {frame_path}")

        image = qt_gui.QImage(str(frame_path))
        if image.isNull():
            raise OSError(f"Failed to decode image frame: {frame_path}")

        self.put(frame_path, image)
        return image


_QWidgetBase = QtWidgets.QWidget if QtWidgets is not None else object
_QMainWindowBase = QtWidgets.QMainWindow if QtWidgets is not None else object
_QThreadBase = QtCore.QThread if QtCore is not None else object


class FrameViewport(_QWidgetBase):
    """Interactive frame viewport displaying only the active QImage as a QPixmap.

    Supports Fit, 1:1 (physical pixels on HiDPI displays), cursor-anchored wheel
    zoom, clamped middle-mouse drag pan, and Reset Zoom.
    """

    def __init__(self, parent: Any = None) -> None:
        qt_core, qt_gui, qt_widgets, _ = _require_qt()
        _ = qt_gui
        super().__init__(parent)
        self._pixmap: Any = None
        self._image_width: int = 0
        self._image_height: int = 0
        self._zoom_factor: float = 1.0
        self._pan_offset: Any = qt_core.QPointF(0.0, 0.0)
        self._view_mode: str = "fit"
        self._panning: bool = False
        self._last_mouse_pos: Any = qt_core.QPointF(0.0, 0.0)
        self._last_dpr: float = self._dpr()

        self.setMinimumSize(320, 180)
        expanding = _qt_enum(qt_widgets.QSizePolicy, "Policy", "Expanding")
        self.setSizePolicy(expanding, expanding)
        self.setMouseTracking(True)
        strong_focus = _qt_enum(qt_core.Qt, "FocusPolicy", "StrongFocus")
        self.setFocusPolicy(strong_focus)

    def _dpr(self) -> float:
        """Return safe positive devicePixelRatioF for Windows HiDPI displays."""
        try:
            dpr = float(self.devicePixelRatioF())
        except Exception:
            dpr = 1.0
        return dpr if math.isfinite(dpr) and dpr > 0.0 else 1.0

    @property
    def device_pixel_ratio(self) -> float:
        return self._dpr()

    @property
    def zoom_factor(self) -> float:
        """Physical screen pixels per source image pixel (1.0 == true 1:1 on HiDPI)."""
        return self._zoom_factor

    @property
    def effective_scale(self) -> float:
        """Logical widget pixels per source image pixel."""
        return self._zoom_factor / self._dpr()

    @property
    def pan_offset(self) -> Any:
        return QtCore.QPointF(self._pan_offset)

    @property
    def view_mode(self) -> str:
        return self._view_mode

    def _has_image(self) -> bool:
        return self._pixmap is not None and not self._pixmap.isNull() and self._image_width > 0 and self._image_height > 0

    def _compute_fit_zoom(self) -> float:
        if not self._has_image():
            return 1.0
        vw = float(self.width())
        vh = float(self.height())
        if vw <= 0.0 or vh <= 0.0:
            return 1.0
        logical_scale = min(vw / float(self._image_width), vh / float(self._image_height))
        return max(MIN_FIT_ZOOM, logical_scale * self._dpr())

    def _clamp_pan_point(self, pan: Any, zoom_factor: float | None = None) -> Any:
        """Clamp pan so the image cannot drift off-screen or expose dead gaps."""
        if not self._has_image():
            return QtCore.QPointF(0.0, 0.0)
        vw = float(self.width())
        vh = float(self.height())
        if vw <= 0.0 or vh <= 0.0:
            return QtCore.QPointF(0.0, 0.0)
        z = self._zoom_factor if zoom_factor is None else float(zoom_factor)
        scale = z / self._dpr()
        draw_w = float(self._image_width) * scale
        draw_h = float(self._image_height) * scale
        max_x = abs(draw_w - vw) / 2.0
        max_y = abs(draw_h - vh) / 2.0
        px = max(-max_x, min(max_x, float(pan.x())))
        py = max(-max_y, min(max_y, float(pan.y())))
        return QtCore.QPointF(px, py)

    def _clamp_pan(self) -> None:
        self._pan_offset = self._clamp_pan_point(self._pan_offset)

    def _sync_dpr(self) -> None:
        dpr = self._dpr()
        if abs(dpr - self._last_dpr) > 1e-6:
            self._last_dpr = dpr
            if self._view_mode == "fit":
                self._zoom_factor = self._compute_fit_zoom()
                self._pan_offset = QtCore.QPointF(0.0, 0.0)
            else:
                self._clamp_pan()

    def _stop_panning(self) -> None:
        if self._panning:
            self._panning = False
            self.unsetCursor()

    def set_image(self, image: Any) -> None:
        """Set the active QImage and convert only this active frame to QPixmap."""
        _, qt_gui, _, _ = _require_qt()
        if image is None or image.isNull():
            self._pixmap = None
            self._image_width = 0
            self._image_height = 0
            self._pan_offset = QtCore.QPointF(0.0, 0.0)
            self._stop_panning()
            self.update()
            return

        dims_changed = (
            image.width() != self._image_width or image.height() != self._image_height
        )
        self._image_width = int(image.width())
        self._image_height = int(image.height())
        pixmap = qt_gui.QPixmap.fromImage(image)
        # Keep source pixmap in 1:1 raw image-pixel coordinates across HiDPI displays.
        if hasattr(pixmap, "setDevicePixelRatio"):
            pixmap.setDevicePixelRatio(1.0)
        self._pixmap = pixmap
        self._last_dpr = self._dpr()
        if self._view_mode == "fit" and dims_changed:
            self._zoom_factor = self._compute_fit_zoom()
            self._pan_offset = QtCore.QPointF(0.0, 0.0)
        else:
            self._clamp_pan()
        self.update()

    def fit_to_view(self) -> None:
        self._stop_panning()
        self._view_mode = "fit"
        self._last_dpr = self._dpr()
        self._pan_offset = QtCore.QPointF(0.0, 0.0)
        self._zoom_factor = self._compute_fit_zoom()
        self.update()

    def set_zoom_1to1(self) -> None:
        self._stop_panning()
        self._view_mode = "1:1"
        self._last_dpr = self._dpr()
        self._zoom_factor = 1.0
        self._pan_offset = QtCore.QPointF(0.0, 0.0)
        self._clamp_pan()
        self.update()

    def reset_zoom(self) -> None:
        self.fit_to_view()

    def zoom_at(self, view_pos: Any, factor: float) -> None:
        """Zoom around view_pos (QPointF) keeping the image point under cursor fixed."""
        if not self._has_image() or not math.isfinite(factor) or factor <= 0.0:
            return
        self._sync_dpr()
        pos = QtCore.QPointF(view_pos)
        old_zoom = self._zoom_factor if self._zoom_factor > 0.0 else 1.0
        min_zoom = min(MIN_ZOOM, self._compute_fit_zoom())
        new_zoom = max(min_zoom, min(MAX_ZOOM, old_zoom * float(factor)))
        vc = QtCore.QPointF(self.width() / 2.0, self.height() / 2.0)
        rel = pos - vc
        ratio = new_zoom / old_zoom
        unclamped_pan = rel - (rel - self._pan_offset) * ratio
        self._zoom_factor = new_zoom
        self._pan_offset = self._clamp_pan_point(unclamped_pan, zoom_factor=new_zoom)
        self._view_mode = "custom"
        self.update()

    def view_to_image(self, view_pos: Any) -> Any:
        """Map a widget logical position to source image pixel coordinates."""
        pos = QtCore.QPointF(view_pos)
        vc = QtCore.QPointF(self.width() / 2.0, self.height() / 2.0)
        ic = QtCore.QPointF(self._image_width / 2.0, self._image_height / 2.0)
        scale = self.effective_scale
        if scale <= 0.0:
            scale = 1.0
        return (pos - vc - self._pan_offset) / scale + ic

    def image_to_view(self, image_pos: Any) -> Any:
        """Map a source image pixel coordinate to widget logical position."""
        pos = QtCore.QPointF(image_pos)
        vc = QtCore.QPointF(self.width() / 2.0, self.height() / 2.0)
        ic = QtCore.QPointF(self._image_width / 2.0, self._image_height / 2.0)
        return vc + self._pan_offset + (pos - ic) * self.effective_scale

    def resizeEvent(self, event: Any) -> None:
        super().resizeEvent(event)
        self._last_dpr = self._dpr()
        if self._view_mode == "fit":
            self._zoom_factor = self._compute_fit_zoom()
            self._pan_offset = QtCore.QPointF(0.0, 0.0)
        else:
            self._clamp_pan()

    def focusOutEvent(self, event: Any) -> None:
        self._stop_panning()
        super().focusOutEvent(event)

    def wheelEvent(self, event: Any) -> None:
        delta = event.angleDelta().y()
        if delta == 0:
            event.ignore()
            return
        steps = float(delta) / 120.0
        factor = ZOOM_STEP ** steps
        self.zoom_at(_event_pos_f(event, QtCore), factor)
        event.accept()

    def mousePressEvent(self, event: Any) -> None:
        middle = _qt_enum(QtCore.Qt, "MouseButton", "MiddleButton")
        if event.button() == middle and self._has_image():
            self._sync_dpr()
            self._panning = True
            self._last_mouse_pos = _event_pos_f(event, QtCore)
            closed_hand = _qt_enum(QtCore.Qt, "CursorShape", "ClosedHandCursor")
            self.setCursor(closed_hand)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: Any) -> None:
        if self._panning:
            pos = _event_pos_f(event, QtCore)
            delta = pos - self._last_mouse_pos
            self._pan_offset = self._clamp_pan_point(self._pan_offset + delta)
            self._last_mouse_pos = pos
            self._view_mode = "custom"
            self.update()
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: Any) -> None:
        middle = _qt_enum(QtCore.Qt, "MouseButton", "MiddleButton")
        if event.button() == middle and self._panning:
            self._stop_panning()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def paintEvent(self, event: Any) -> None:
        _ = event
        self._sync_dpr()
        painter = QtGui.QPainter(self)
        bg = QtGui.QColor("#1c1c1c")
        painter.fillRect(self.rect(), bg)

        if self._has_image():
            scale = self.effective_scale
            smooth = _qt_enum(QtGui.QPainter, "RenderHint", "SmoothPixmapTransform")
            painter.setRenderHint(smooth, scale <= 2.0)

            vc = QtCore.QPointF(self.width() / 2.0, self.height() / 2.0)
            draw_w = float(self._image_width) * scale
            draw_h = float(self._image_height) * scale
            top_left = vc + self._pan_offset - QtCore.QPointF(draw_w / 2.0, draw_h / 2.0)
            target = QtCore.QRectF(top_left.x(), top_left.y(), draw_w, draw_h)
            source = QtCore.QRectF(0.0, 0.0, float(self._image_width), float(self._image_height))
            painter.drawPixmap(target, self._pixmap, source)
        else:
            painter.setPen(QtGui.QColor("#7a7a7a"))
            align_center = _qt_enum(QtCore.Qt, "AlignmentFlag", "AlignCenter")
            painter.drawText(self.rect(), align_center, "No sequence loaded")

        painter.setPen(QtGui.QColor("#3c3c3c"))
        painter.drawRect(self.rect().adjusted(0, 0, -1, -1))
        painter.end()


class EncodeWorker(_QThreadBase):
    """Background QThread worker invoking Qt-free ffmpeg_encode.encode_mp4()."""

    if QtCore is not None:
        progress = QtCore.Signal(int) if hasattr(QtCore, "Signal") else QtCore.pyqtSignal(int)
        finished_ok = QtCore.Signal(str) if hasattr(QtCore, "Signal") else QtCore.pyqtSignal(str)
        failed = QtCore.Signal(str) if hasattr(QtCore, "Signal") else QtCore.pyqtSignal(str)
        cancelled = QtCore.Signal() if hasattr(QtCore, "Signal") else QtCore.pyqtSignal()

    def __init__(
        self,
        ffmpeg_exe: Path | str,
        input_pattern: str,
        output_mp4: Path | str,
        fps: float,
        start_number: int,
        encoder: str | None,
        controller: _ffmpeg_encode.EncodeController,
        parent: Any = None,
    ) -> None:
        _require_qt()
        super().__init__(parent)
        self.ffmpeg_exe = Path(ffmpeg_exe)
        self.input_pattern = str(input_pattern)
        self.output_mp4 = Path(output_mp4)
        self.fps = float(fps)
        self.start_number = int(start_number)
        self.encoder = encoder
        self.controller = controller

    def run(self) -> None:
        try:
            result = _ffmpeg_encode.encode_mp4(
                ffmpeg_exe=self.ffmpeg_exe,
                input_pattern=self.input_pattern,
                output_mp4=self.output_mp4,
                fps=self.fps,
                start_number=self.start_number,
                encoder=self.encoder,
                on_progress=lambda frame_idx: self.progress.emit(int(frame_idx)),
                controller=self.controller,
            )
            self.finished_ok.emit(str(result))
        except _ffmpeg_encode.EncodeCancelledError:
            self.cancelled.emit()
        except Exception as exc:
            self.failed.emit(str(exc))


class FlipbookPlayerWindow(_QMainWindowBase):
    """Minimal flipbook capture, playback, and non-blocking MP4 encode window."""

    def __init__(
        self,
        parent: Any = None,
        cache_bytes: int = DEFAULT_CACHE_BYTES,
    ) -> None:
        _require_qt()
        super().__init__(parent)

        self.setWindowTitle("Flipbook Player")
        self.resize(DEFAULT_WIDTH, DEFAULT_HEIGHT)
        self.setMinimumSize(860, 520)
        self.setStyleSheet(STYLESHEET)

        # Playback & cache state
        self._cache = FrameCache(max_bytes=cache_bytes)
        self._frame_paths: list[Path] = []
        self._current_index: int = 0
        self._start_frame_number: int = DEFAULT_START_FRAME
        self._playing: bool = False
        self._loop: bool = True
        self._fps_override: float = DEFAULT_FPS

        # Staging & encode state
        self._staging_dir: Path | None = None
        self._active_staging_dir: Path | None = None
        self._active_output_mp4: Path | None = None
        self._active_total_frames: int = 0
        self._encode_controller = _ffmpeg_encode.EncodeController()
        self._encode_worker: EncodeWorker | None = None
        self._ffmpeg_exe: Path | None = None
        self._ffmpeg_warnings: list[str] = []
        self._ffmpeg_error: str | None = None

        self._play_timer = QtCore.QTimer(self)
        self._play_timer.timeout.connect(self._on_playback_tick)

        self._build_ui()
        self._wire_signals()
        self._update_playback_controls()
        self._update_frame_readout()
        self.refresh_ffmpeg_status()

    def _build_ui(self) -> None:
        central = QtWidgets.QWidget(self)
        self.setCentralWidget(central)
        root_layout = QtWidgets.QVBoxLayout(central)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)

        # 1. Viewport
        self.viewport = FrameViewport(central)
        root_layout.addWidget(self.viewport, stretch=1)

        # 2. Playback + Viewport controls bar
        playback_frame = QtWidgets.QFrame(central)
        playback_frame.setObjectName("ControlBar")
        playback_layout = QtWidgets.QHBoxLayout(playback_frame)
        playback_layout.setContentsMargins(10, 6, 10, 6)
        playback_layout.setSpacing(8)

        self.play_pause_button = QtWidgets.QPushButton("Play", playback_frame)
        self.play_pause_button.setFixedWidth(64)
        self.loop_checkbox = QtWidgets.QCheckBox("Loop", playback_frame)
        self.loop_checkbox.setChecked(self._loop)

        horiz = _qt_enum(QtCore.Qt, "Orientation", "Horizontal")
        self.scrubber_slider = QtWidgets.QSlider(horiz, playback_frame)
        self.scrubber_slider.setMinimum(0)
        self.scrubber_slider.setMaximum(0)
        self.scrubber_slider.setValue(0)

        self.frame_label = QtWidgets.QLabel("0 / 0", playback_frame)
        self.frame_label.setObjectName("FrameReadout")
        self.frame_label.setMinimumWidth(110)
        align_right = _qt_enum(QtCore.Qt, "AlignmentFlag", "AlignRight")
        align_vcenter = _qt_enum(QtCore.Qt, "AlignmentFlag", "AlignVCenter")
        self.frame_label.setAlignment(align_right | align_vcenter)

        fps_ovr_label = QtWidgets.QLabel("FPS", playback_frame)
        self.fps_override_spin = QtWidgets.QDoubleSpinBox(playback_frame)
        self.fps_override_spin.setRange(0.1, 240.0)
        self.fps_override_spin.setDecimals(2)
        self.fps_override_spin.setSingleStep(1.0)
        self.fps_override_spin.setValue(DEFAULT_FPS)
        self.fps_override_spin.setFixedWidth(72)

        divider = QtWidgets.QFrame(playback_frame)
        divider.setObjectName("Divider")

        self.fit_button = QtWidgets.QPushButton("Fit", playback_frame)
        self.zoom_1to1_button = QtWidgets.QPushButton("1:1", playback_frame)
        self.reset_zoom_button = QtWidgets.QPushButton("Reset Zoom", playback_frame)

        playback_layout.addWidget(self.play_pause_button)
        playback_layout.addWidget(self.loop_checkbox)
        playback_layout.addWidget(self.scrubber_slider, stretch=1)
        playback_layout.addWidget(self.frame_label)
        playback_layout.addWidget(fps_ovr_label)
        playback_layout.addWidget(self.fps_override_spin)
        playback_layout.addWidget(divider)
        playback_layout.addWidget(self.fit_button)
        playback_layout.addWidget(self.zoom_1to1_button)
        playback_layout.addWidget(self.reset_zoom_button)
        root_layout.addWidget(playback_frame)

        # 3. Capture / Save controls bar
        capture_frame = QtWidgets.QFrame(central)
        capture_frame.setObjectName("ControlBar")
        capture_vbox = QtWidgets.QVBoxLayout(capture_frame)
        capture_vbox.setContentsMargins(10, 6, 10, 6)
        capture_vbox.setSpacing(6)

        row1 = QtWidgets.QHBoxLayout()
        row1.setSpacing(8)

        row1.addWidget(QtWidgets.QLabel("Start", capture_frame))
        self.start_frame_spin = QtWidgets.QSpinBox(capture_frame)
        self.start_frame_spin.setRange(-100000, 100000)
        self.start_frame_spin.setValue(DEFAULT_START_FRAME)
        self.start_frame_spin.setFixedWidth(74)
        row1.addWidget(self.start_frame_spin)

        row1.addWidget(QtWidgets.QLabel("End", capture_frame))
        self.end_frame_spin = QtWidgets.QSpinBox(capture_frame)
        self.end_frame_spin.setRange(-100000, 100000)
        self.end_frame_spin.setValue(DEFAULT_END_FRAME)
        self.end_frame_spin.setFixedWidth(74)
        row1.addWidget(self.end_frame_spin)

        row1.addWidget(QtWidgets.QLabel("Size", capture_frame))
        self.width_spin = QtWidgets.QSpinBox(capture_frame)
        self.width_spin.setRange(1, 32768)
        self.width_spin.setValue(DEFAULT_WIDTH)
        self.width_spin.setFixedWidth(74)
        row1.addWidget(self.width_spin)

        row1.addWidget(QtWidgets.QLabel("x", capture_frame))
        self.height_spin = QtWidgets.QSpinBox(capture_frame)
        self.height_spin.setRange(1, 32768)
        self.height_spin.setValue(DEFAULT_HEIGHT)
        self.height_spin.setFixedWidth(74)
        row1.addWidget(self.height_spin)

        row1.addWidget(QtWidgets.QLabel("FPS", capture_frame))
        self.fps_spin = QtWidgets.QDoubleSpinBox(capture_frame)
        self.fps_spin.setRange(0.1, 240.0)
        self.fps_spin.setDecimals(2)
        self.fps_spin.setSingleStep(1.0)
        self.fps_spin.setValue(DEFAULT_FPS)
        self.fps_spin.setFixedWidth(72)
        row1.addWidget(self.fps_spin)

        row1.addWidget(QtWidgets.QLabel("Format", capture_frame))
        self.format_combo = QtWidgets.QComboBox(capture_frame)
        self.format_combo.addItems(["MP4", "JPG Sequence"])
        self.format_combo.setFixedWidth(116)
        row1.addWidget(self.format_combo)

        self.overlay_checkbox = QtWidgets.QCheckBox("Frame Overlay", capture_frame)
        self.overlay_checkbox.setChecked(False)
        row1.addWidget(self.overlay_checkbox)
        row1.addStretch(1)
        capture_vbox.addLayout(row1)

        row2 = QtWidgets.QHBoxLayout()
        row2.setSpacing(8)
        row2.addWidget(QtWidgets.QLabel("Output", capture_frame))

        default_out = _REPO_ROOT / "previs" / "flipbook.mp4"
        self.output_path_edit = QtWidgets.QLineEdit(str(default_out), capture_frame)
        row2.addWidget(self.output_path_edit, stretch=1)

        self.browse_button = QtWidgets.QPushButton("Browse...", capture_frame)
        row2.addWidget(self.browse_button)

        self.open_folder_button = QtWidgets.QPushButton("Open Output Folder", capture_frame)
        row2.addWidget(self.open_folder_button)

        self.cancel_button = QtWidgets.QPushButton("Cancel", capture_frame)
        self.cancel_button.setObjectName("CancelButton")
        self.cancel_button.setEnabled(False)
        row2.addWidget(self.cancel_button)

        self.capture_button = QtWidgets.QPushButton("Capture", capture_frame)
        self.capture_button.setObjectName("PrimaryButton")
        self.capture_button.setMinimumWidth(88)
        row2.addWidget(self.capture_button)

        capture_vbox.addLayout(row2)
        root_layout.addWidget(capture_frame)

        # 4. Status / progress strip
        status_frame = QtWidgets.QFrame(central)
        status_frame.setObjectName("StatusBarFrame")
        status_layout = QtWidgets.QHBoxLayout(status_frame)
        status_layout.setContentsMargins(10, 4, 10, 4)
        status_layout.setSpacing(10)

        self.status_label = QtWidgets.QLabel("Ready", status_frame)
        self.status_label.setObjectName("StatusLabel")
        self.status_label.setWordWrap(False)
        expanding_h = _qt_enum(QtWidgets.QSizePolicy, "Policy", "Expanding")
        preferred_v = _qt_enum(QtWidgets.QSizePolicy, "Policy", "Preferred")
        self.status_label.setSizePolicy(expanding_h, preferred_v)

        self.progress_bar = QtWidgets.QProgressBar(status_frame)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setFixedWidth(180)
        self.progress_bar.setVisible(False)

        status_layout.addWidget(self.status_label, stretch=1)
        status_layout.addWidget(self.progress_bar)
        root_layout.addWidget(status_frame)

    def _wire_signals(self) -> None:
        self.play_pause_button.clicked.connect(self.toggle_play)
        self.loop_checkbox.toggled.connect(self.set_loop)
        self.scrubber_slider.valueChanged.connect(self._on_scrubber_changed)
        self.fps_override_spin.valueChanged.connect(self.set_fps_override)

        self.fit_button.clicked.connect(self.viewport.fit_to_view)
        self.zoom_1to1_button.clicked.connect(self.viewport.set_zoom_1to1)
        self.reset_zoom_button.clicked.connect(self.viewport.reset_zoom)

        self.format_combo.currentTextChanged.connect(self._on_format_changed)
        self.browse_button.clicked.connect(self._on_browse_clicked)
        self.open_folder_button.clicked.connect(self.open_output_folder)
        self.cancel_button.clicked.connect(lambda: self.cancel_encode())
        self.capture_button.clicked.connect(self.on_capture_clicked)

    # ------------------------------------------------------------------
    # Status helpers
    # ------------------------------------------------------------------
    def _set_status(self, text: str) -> None:
        compact = " | ".join(line.strip() for line in str(text).splitlines() if line.strip())
        self.status_label.setText(compact)
        self.status_label.setToolTip(str(text))

    def refresh_ffmpeg_status(self) -> Path | None:
        """Probe FFmpeg discovery without failing JPG capture or playback."""
        disc_warnings: list[str] = []
        try:
            exe = _ffmpeg_encode.discover_ffmpeg(warnings=disc_warnings)
            self._ffmpeg_exe = exe
            self._ffmpeg_warnings = disc_warnings
            self._ffmpeg_error = None
            if disc_warnings:
                self._set_status(f"Warning: {'; '.join(disc_warnings)} | Using FFmpeg: {exe}")
            else:
                self._set_status(f"FFmpeg ready: {exe}")
            return exe
        except _ffmpeg_encode.FFmpegNotFoundError as exc:
            self._ffmpeg_exe = None
            self._ffmpeg_warnings = disc_warnings
            self._ffmpeg_error = str(exc)
            msg = f"FFmpeg unavailable (JPG capture & playback still enabled): {exc}"
            self._set_status(msg)
            return None

    # ------------------------------------------------------------------
    # Playback API
    # ------------------------------------------------------------------
    def _update_playback_controls(self) -> None:
        has_frames = bool(self._frame_paths)
        self.play_pause_button.setEnabled(has_frames)
        self.scrubber_slider.setEnabled(has_frames)
        self.play_pause_button.setText("Pause" if self._playing else "Play")

    def _update_frame_readout(self) -> None:
        count = len(self._frame_paths)
        if count == 0:
            self.frame_label.setText("0 / 0")
            return
        idx = max(0, min(self._current_index, count - 1))
        frame_num = _parse_frame_number(
            self._frame_paths[idx], self._start_frame_number + idx
        )
        self.frame_label.setText(f"F{frame_num} ({idx + 1}/{count})")

    def _sync_timer_interval(self) -> None:
        fps = max(0.1, float(self._fps_override))
        interval_ms = max(1, int(round(1000.0 / fps)))
        self._play_timer.setInterval(interval_ms)

    def load_sequence(
        self,
        frame_paths: list[Path | str],
        start_frame: int | None = None,
        staging_dir: Path | None = None,
    ) -> None:
        """Load a sequence of image file paths for playback."""
        self._stop_playback()
        self._cache.clear()
        self._frame_paths = [Path(p) for p in frame_paths]
        self._current_index = 0
        if staging_dir is not None:
            self._staging_dir = Path(staging_dir)

        if start_frame is not None:
            self._start_frame_number = int(start_frame)
        elif self._frame_paths:
            self._start_frame_number = _parse_frame_number(
                self._frame_paths[0], self.start_frame_spin.value()
            )
        else:
            self._start_frame_number = self.start_frame_spin.value()

        self.scrubber_slider.blockSignals(True)
        self.scrubber_slider.setMinimum(0)
        self.scrubber_slider.setMaximum(max(0, len(self._frame_paths) - 1))
        self.scrubber_slider.setValue(0)
        self.scrubber_slider.blockSignals(False)

        self._update_playback_controls()
        if self._frame_paths:
            self.set_frame(0)
        else:
            self.viewport.set_image(None)
            self._update_frame_readout()

    def set_frame(self, index: int) -> None:
        """Display frame at sequence index using the bounded LRU QImage cache."""
        if not self._frame_paths:
            self._current_index = 0
            self.viewport.set_image(None)
            self._update_frame_readout()
            return

        clamped = max(0, min(int(index), len(self._frame_paths) - 1))
        self._current_index = clamped

        self.scrubber_slider.blockSignals(True)
        self.scrubber_slider.setValue(clamped)
        self.scrubber_slider.blockSignals(False)

        path = self._frame_paths[clamped]
        try:
            image = self._cache.get(path)
            self.viewport.set_image(image)
        except Exception as exc:
            self.viewport.set_image(None)
            self._set_status(f"Failed to load frame {path.name}: {exc}")

        self._update_frame_readout()

    def _on_scrubber_changed(self, value: int) -> None:
        self.set_frame(value)

    def _stop_playback(self) -> None:
        self._playing = False
        self._play_timer.stop()
        self.play_pause_button.setText("Play")

    def toggle_play(self) -> None:
        if not self._frame_paths:
            return
        if self._playing:
            self._stop_playback()
            return
        if not self._loop and self._current_index >= len(self._frame_paths) - 1:
            self.set_frame(0)
        self._playing = True
        self._sync_timer_interval()
        self._play_timer.start()
        self.play_pause_button.setText("Pause")

    def set_loop(self, enabled: bool) -> None:
        self._loop = bool(enabled)
        self.loop_checkbox.blockSignals(True)
        self.loop_checkbox.setChecked(self._loop)
        self.loop_checkbox.blockSignals(False)

    def set_fps_override(self, fps: float) -> None:
        clamped = max(0.1, min(240.0, float(fps)))
        self._fps_override = clamped
        self.fps_override_spin.blockSignals(True)
        self.fps_override_spin.setValue(clamped)
        self.fps_override_spin.blockSignals(False)
        if self._playing:
            self._sync_timer_interval()

    def _on_playback_tick(self) -> None:
        if not self._frame_paths:
            self._stop_playback()
            return
        next_idx = self._current_index + 1
        if next_idx >= len(self._frame_paths):
            if self._loop:
                next_idx = 0
            else:
                self._stop_playback()
                return
        self.set_frame(next_idx)

    # ------------------------------------------------------------------
    # Capture / Save & Output Folder
    # ------------------------------------------------------------------
    def _selected_format(self) -> str:
        return "mp4" if self.format_combo.currentText().strip().upper() == "MP4" else "jpg"

    def _on_format_changed(self, text: str) -> None:
        current = self.output_path_edit.text().strip()
        if not current:
            return
        path = Path(current)
        if text.strip().upper() == "MP4":
            if path.suffix.lower() != ".mp4":
                new_path = path.with_suffix(".mp4") if path.suffix else path / "flipbook.mp4"
                self.output_path_edit.setText(str(new_path))
        else:
            if path.suffix.lower() == ".mp4":
                self.output_path_edit.setText(str(path.parent))

    def _on_browse_clicked(self) -> None:
        current = self.output_path_edit.text().strip() or str(_REPO_ROOT / "previs")
        if self._selected_format() == "mp4":
            selected, _ = QtWidgets.QFileDialog.getSaveFileName(
                self,
                "Select Output MP4",
                current,
                "MP4 Video (*.mp4);;All Files (*)",
            )
        else:
            selected = QtWidgets.QFileDialog.getExistingDirectory(
                self,
                "Select Output JPG Folder",
                current,
            )
        if selected:
            self.output_path_edit.setText(os.path.normpath(selected))

    def open_output_folder(self) -> bool:
        """Open the target output folder in the OS file explorer."""
        raw = self.output_path_edit.text().strip()
        if not raw:
            self._set_status("Output path is empty.")
            return False

        target = Path(raw)
        if target.is_dir():
            folder = target
        elif target.suffix:
            folder = target.parent
        elif self._selected_format() == "jpg":
            folder = target
        else:
            folder = target.parent

        folder_str = os.path.normpath(str(folder))
        if os.name == "nt" and hasattr(os, "startfile"):
            try:
                os.startfile(folder_str)  # type: ignore[attr-defined]
                self._set_status(f"Opened folder: {folder_str}")
                return True
            except OSError as exc:
                # Fall through to QDesktopServices before reporting failure.
                last_err = str(exc)
        else:
            last_err = ""

        url = QtCore.QUrl.fromLocalFile(folder_str)
        opened = bool(QtGui.QDesktopServices.openUrl(url))
        if opened:
            self._set_status(f"Opened folder: {folder_str}")
        else:
            detail = f" ({last_err})" if last_err else ""
            self._set_status(f"Could not open folder: {folder_str}{detail}")
        return opened

    def _cleanup_staging_dir(self, target_dir: Path | None) -> None:
        if target_dir is None:
            return
        try:
            _capture.cleanup_staging(target_dir)
        except Exception as exc:
            self._set_status(f"Warning: staging cleanup failed for {target_dir}: {exc}")
        if self._staging_dir is not None and _normalize_cache_key(self._staging_dir) == _normalize_cache_key(target_dir):
            self._staging_dir = None

    def _build_capture_config(self) -> _capture.CaptureConfig:
        output_text = self.output_path_edit.text().strip()
        return _capture.CaptureConfig(
            start_frame=int(self.start_frame_spin.value()),
            end_frame=int(self.end_frame_spin.value()),
            step=1,
            width=int(self.width_spin.value()),
            height=int(self.height_spin.value()),
            fps=float(self.fps_spin.value()),
            output_path=Path(output_text) if output_text else Path(""),
            output_format=self._selected_format(),
            frame_overlay=bool(self.overlay_checkbox.isChecked()),
        )

    def on_capture_clicked(self) -> None:
        if self._is_encoding():
            self._set_status("Encode already in progress. Cancel it before capturing again.")
            return

        cfg = self._build_capture_config()
        try:
            _capture.validate_config(cfg)
        except _capture.CaptureError as exc:
            self._set_status(f"Invalid settings: {exc}")
            return

        ffmpeg_exe: Path | None = None
        encoder: str | None = None
        if cfg.output_format == "mp4":
            disc_warnings: list[str] = []
            try:
                ffmpeg_exe = _ffmpeg_encode.discover_ffmpeg(warnings=disc_warnings)
                self._ffmpeg_exe = ffmpeg_exe
                self._ffmpeg_warnings = disc_warnings
                self._ffmpeg_error = None
            except _ffmpeg_encode.FFmpegNotFoundError as exc:
                self._ffmpeg_exe = None
                self._ffmpeg_warnings = disc_warnings
                self._ffmpeg_error = str(exc)
                self._set_status(f"Cannot encode MP4 — FFmpeg not found: {exc}")
                return

            try:
                encoder = _ffmpeg_encode.probe_h264_encoder(ffmpeg_exe)
            except _ffmpeg_encode.EncodeError as exc:
                self._set_status(f"Cannot encode MP4 — no H.264 encoder available: {exc}")
                return

        # Clean up any staging JPGs left over from the previous capture.
        if self._staging_dir is not None:
            old_staging = self._staging_dir
            self._staging_dir = None
            self._cache.clear()
            self._frame_paths = []
            self.viewport.set_image(None)
            self._cleanup_staging_dir(old_staging)

        staging_dir: Path | None = None
        if cfg.output_format == "mp4":
            staging_dir = Path(tempfile.mkdtemp(prefix="flipbook_stage_"))

        self._set_status("Capturing viewport frames...")
        QtWidgets.QApplication.processEvents()

        try:
            frame_paths = _capture.capture_frames(cfg, staging_dir=staging_dir)
        except _capture.CaptureError as exc:
            if staging_dir is not None:
                self._cleanup_staging_dir(staging_dir)
            self._set_status(f"Capture failed: {exc}")
            return
        except Exception as exc:
            if staging_dir is not None:
                self._cleanup_staging_dir(staging_dir)
            self._set_status(f"Unexpected capture error: {exc}")
            return

        if not frame_paths:
            if staging_dir is not None:
                self._cleanup_staging_dir(staging_dir)
            self._set_status("Capture completed with no frames produced.")
            return

        # Keep staging alive so the captured/encoded sequence stays playable immediately.
        self.load_sequence(frame_paths, start_frame=cfg.start_frame, staging_dir=staging_dir)
        self.set_fps_override(cfg.fps)

        if cfg.output_format == "jpg":
            self._set_status(f"Captured {len(frame_paths)} JPG frame(s) to {cfg.output_path}")
            return

        _, input_pattern = _capture.build_frame_patterns(
            staging_dir if staging_dir is not None else frame_paths[0].parent
        )
        self.start_encode(
            frame_paths=frame_paths,
            output_mp4=cfg.output_path,
            fps=cfg.fps,
            start_number=cfg.start_frame,
            input_pattern=input_pattern,
            staging_dir=staging_dir,
            ffmpeg_exe=ffmpeg_exe,
            encoder=encoder,
        )

    # ------------------------------------------------------------------
    # Non-blocking Encode Lifecycle
    # ------------------------------------------------------------------
    def _is_encoding(self) -> bool:
        return self._encode_worker is not None and self._encode_worker.isRunning()

    def _set_encoding_ui_state(self, active: bool) -> None:
        self.cancel_button.setEnabled(active)
        self.capture_button.setEnabled(not active)
        self.progress_bar.setVisible(active)
        if active:
            self.progress_bar.setValue(0)

    def start_encode(
        self,
        frame_paths: list[Path | str] | None = None,
        output_mp4: Path | str | None = None,
        fps: float | None = None,
        start_number: int | None = None,
        input_pattern: str | None = None,
        staging_dir: Path | None = None,
        ffmpeg_exe: Path | str | None = None,
        encoder: str | None = None,
    ) -> None:
        """Start non-blocking MP4 encoding on a background QThread."""
        if self._is_encoding():
            self._set_status("Encode already in progress.")
            return

        paths = [Path(p) for p in frame_paths] if frame_paths is not None else list(self._frame_paths)
        if input_pattern is None:
            if not paths:
                self._set_status("No frames available to encode.")
                return
            inferred_pattern, inferred_start = _infer_sequence_pattern(paths[0])
            pattern = inferred_pattern
            if start_number is None:
                start_number = inferred_start
        else:
            pattern = str(input_pattern)
            if start_number is None:
                start_number = self._start_frame_number

        out_path = Path(output_mp4) if output_mp4 is not None else Path(self.output_path_edit.text().strip())
        encode_fps = float(fps) if fps is not None else float(self.fps_spin.value())

        disc_warnings: list[str] = []
        if ffmpeg_exe is None:
            try:
                resolved_ffmpeg = _ffmpeg_encode.discover_ffmpeg(warnings=disc_warnings)
                self._ffmpeg_exe = resolved_ffmpeg
                self._ffmpeg_warnings = disc_warnings
                self._ffmpeg_error = None
            except _ffmpeg_encode.FFmpegNotFoundError as exc:
                self._ffmpeg_exe = None
                self._ffmpeg_warnings = disc_warnings
                self._ffmpeg_error = str(exc)
                self._set_status(f"MP4 encode error — FFmpeg not found: {exc}")
                return
        else:
            resolved_ffmpeg = Path(ffmpeg_exe)

        resolved_encoder = encoder
        if resolved_encoder is None:
            try:
                resolved_encoder = _ffmpeg_encode.probe_h264_encoder(resolved_ffmpeg)
            except _ffmpeg_encode.EncodeError as exc:
                self._set_status(f"MP4 encode error — encoder probe failed: {exc}")
                return

        # Fresh controller per encode job so winding-down jobs never collide with new ones.
        controller = _ffmpeg_encode.EncodeController()
        self._encode_controller = controller
        self._active_staging_dir = Path(staging_dir) if staging_dir is not None else None
        self._active_output_mp4 = out_path
        self._active_total_frames = max(1, len(paths)) if paths else 0

        # parent=None avoids Qt destroying a running QThread if the window is torn down directly.
        worker = EncodeWorker(
            ffmpeg_exe=resolved_ffmpeg,
            input_pattern=pattern,
            output_mp4=out_path,
            fps=encode_fps,
            start_number=int(start_number),
            encoder=resolved_encoder,
            controller=controller,
            parent=None,
        )
        queued = _qt_enum(QtCore.Qt, "ConnectionType", "QueuedConnection")
        worker.progress.connect(self._on_encode_progress, queued)
        worker.finished_ok.connect(self._on_encode_finished, queued)
        worker.failed.connect(self._on_encode_failed, queued)
        worker.cancelled.connect(self._on_encode_cancelled, queued)
        worker.finished.connect(self._on_encode_thread_finished, queued)

        self._encode_worker = worker
        self._set_encoding_ui_state(True)

        prefix = f"Warning: {'; '.join(disc_warnings)} | " if disc_warnings else ""
        self._set_status(f"{prefix}Encoding MP4 ({resolved_encoder}) -> {out_path}")
        worker.start()

    def _delete_partial_output(self, output_mp4: Path | None) -> None:
        if output_mp4 is None:
            return
        try:
            if output_mp4.exists():
                output_mp4.unlink()
        except OSError:
            pass

    def _handle_aborted_encode_cleanup(self) -> None:
        partial_mp4 = self._active_output_mp4
        staging_dir = self._active_staging_dir
        self._active_output_mp4 = None
        self._active_staging_dir = None

        self._delete_partial_output(partial_mp4)
        if staging_dir is not None:
            if self._staging_dir is not None and _normalize_cache_key(self._staging_dir) == _normalize_cache_key(staging_dir):
                self._stop_playback()
                self._cache.clear()
                self._frame_paths = []
                self.viewport.set_image(None)
                self._update_playback_controls()
                self._update_frame_readout()
            self._cleanup_staging_dir(staging_dir)

    def _on_encode_progress(self, frame_idx: int) -> None:
        if self._active_total_frames > 0:
            pct = max(0, min(100, int(round((float(frame_idx) / float(self._active_total_frames)) * 100.0))))
            self.progress_bar.setValue(pct)
            self._set_status(f"Encoding frame {frame_idx}/{self._active_total_frames} ({pct}%)...")
        else:
            self._set_status(f"Encoding frame {frame_idx}...")

    def _on_encode_finished(self, output_path: str) -> None:
        # Keep staging JPGs alive so the just-encoded clip stays playable/scrubbable.
        self._active_output_mp4 = None
        self._active_staging_dir = None
        self.progress_bar.setValue(100)
        self._set_encoding_ui_state(False)
        warn_prefix = f"Warning: {'; '.join(self._ffmpeg_warnings)} | " if self._ffmpeg_warnings else ""
        self._set_status(f"{warn_prefix}Encoded MP4: {output_path}")

    def _on_encode_failed(self, error_message: str) -> None:
        self._handle_aborted_encode_cleanup()
        self._set_encoding_ui_state(False)
        self._set_status(f"Encode failed: {error_message}")

    def _on_encode_cancelled(self) -> None:
        self._handle_aborted_encode_cleanup()
        self._set_encoding_ui_state(False)
        self._set_status("Encode cancelled; partial MP4 and staging frames removed.")

    def _on_encode_thread_finished(self) -> None:
        sender = self.sender()
        if sender is not None:
            sender.deleteLater()
        if sender is not None and sender is not self._encode_worker:
            return
        worker = self._encode_worker
        self._encode_worker = None
        if worker is not None and sender is None:
            worker.deleteLater()

    def _disconnect_worker_signals(self, worker: Any) -> None:
        for sig_name in ("progress", "finished_ok", "failed", "cancelled", "finished"):
            sig = getattr(worker, sig_name, None)
            if sig is not None:
                try:
                    sig.disconnect()
                except (RuntimeError, TypeError):
                    pass

    def cancel_encode(self, wait_timeout_ms: int = 3000) -> None:
        """Cancel an active encode, wait for worker exit, and remove partial files."""
        worker = self._encode_worker
        if worker is None:
            self._encode_controller.cancel(timeout=min(2.0, max(0.1, wait_timeout_ms / 1000.0)))
            self._handle_aborted_encode_cleanup()
            self._set_encoding_ui_state(False)
            return

        # Prevent queued signals from overwriting cleanup status once cancelled synchronously.
        self._disconnect_worker_signals(worker)

        # Terminate FFmpeg process tree (terminate -> wait 2s -> kill -> reap).
        cancel_sec = min(2.0, max(0.2, wait_timeout_ms / 1000.0))
        self._encode_controller.cancel(timeout=cancel_sec)

        if worker.isRunning():
            finished = worker.wait(int(wait_timeout_ms))
            if not finished:
                self._encode_controller.cancel(timeout=0.5)
                finished = worker.wait(1000)
        else:
            finished = True

        self._handle_aborted_encode_cleanup()
        self._set_encoding_ui_state(False)
        self._encode_worker = None
        if finished:
            worker.deleteLater()
            self._set_status("Encode cancelled; partial MP4 and staging frames removed.")
        else:
            # Never call unsafe QThread.terminate(); keep reference so it is not GC'd while exiting.
            self._stale_workers = getattr(self, "_stale_workers", [])
            self._stale_workers.append(worker)
            self._set_status("Cancel requested; waiting for worker thread shutdown.")

    # ------------------------------------------------------------------
    # Close lifecycle
    # ------------------------------------------------------------------
    def closeEvent(self, event: Any) -> None:
        self._stop_playback()
        if self._encode_worker is not None:
            self.cancel_encode(wait_timeout_ms=3000)
        elif self._active_staging_dir is not None or self._active_output_mp4 is not None:
            self._handle_aborted_encode_cleanup()
        if self._staging_dir is not None:
            staging_to_clean = self._staging_dir
            self._staging_dir = None
            self._cache.clear()
            self._cleanup_staging_dir(staging_to_clean)
        super().closeEvent(event)


def launch(parent: Any = None) -> FlipbookPlayerWindow:
    """Create and show a FlipbookPlayerWindow instance."""
    _, _, qt_widgets, _ = _require_qt()
    app = qt_widgets.QApplication.instance()
    if app is None:
        app = qt_widgets.QApplication([])
    window = FlipbookPlayerWindow(parent=parent)
    window.show()
    return window


__all__ = [
    "DEFAULT_CACHE_BYTES",
    "STYLESHEET",
    "EncodeWorker",
    "FlipbookPlayerWindow",
    "FrameCache",
    "FrameViewport",
    "QT_BINDING",
    "launch",
    "load_qt",
]
