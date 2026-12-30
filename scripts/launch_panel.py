"""Shelf, menu, and standalone entrypoint for the Houdini Flipbook Player."""

from __future__ import annotations

from pathlib import Path
import sys
from typing import Any

# Ensure repo root is on sys.path so `scripts.player_ui` resolves from anywhere.
_SCRIPT_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _SCRIPT_DIR.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

try:
    from scripts import player_ui
except ImportError:
    import player_ui  # type: ignore[no-redef]

# Keep a module-level singleton reference so Houdini does not garbage-collect the window.
_WINDOW: Any = None


def _get_houdini_main_window() -> Any:
    """Return hou.qt.mainWindow() when running inside Houdini UI, else None."""
    try:
        import hou  # type: ignore[import-not-found]
    except ImportError:
        return None
    if not hou.isUIAvailable():
        return None
    try:
        return hou.qt.mainWindow()
    except Exception:
        return None


def launch_panel() -> player_ui.FlipbookPlayerWindow:
    """Launch or focus the Flipbook Player window.

    Inside Houdini UI (`happrentice.exe`), attaches to `hou.qt.mainWindow()` and
    retains a module-level singleton reference. Outside Houdini, creates a
    standalone `QApplication` and runs its event loop when invoked as `__main__`.
    """
    global _WINDOW
    parent = _get_houdini_main_window()

    if _WINDOW is not None:
        try:
            _WINDOW.show()
            _WINDOW.raise_()
            _WINDOW.activateWindow()
            return _WINDOW
        except RuntimeError:
            # Underlying C++ Qt object was deleted; recreate cleanly.
            _WINDOW = None

    _WINDOW = player_ui.launch(parent=parent)
    return _WINDOW


def _main() -> int:
    _, _, qt_widgets, _ = player_ui.load_qt()
    app = qt_widgets.QApplication.instance()
    created_app = False
    if app is None:
        app = qt_widgets.QApplication(sys.argv)
        created_app = True

    launch_panel()
    if created_app and _get_houdini_main_window() is None:
        if hasattr(app, "exec"):
            return int(app.exec())
        return int(app.exec_())
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
