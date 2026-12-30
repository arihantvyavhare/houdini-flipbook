# AGENTS.md

Read `BRIEF.md` for full architecture, module contracts, and acceptance tests.

## Stack & Environment
- Windows + Houdini 22.0.466 Apprentice (`.hipnc` only; `hython.exe`, `happrentice.exe`).
- Plain-text Python 3.13 stdlib only — no third-party pip dependencies.
- Qt binding detection order: `hutil.Qt` → `PySide6` → `PySide2`.
- Keep `ffmpeg_encode.py` Qt-free so it runs identically in UI, `hython`, and CI.

## Hard Invariants
- FFmpeg discovery order: `PDG_FFMPEG` → `$HFS/bin/hffmpeg.exe` (or `ffmpeg.exe`) → system `PATH`.
- If `PDG_FFMPEG` is invalid/broken, warn clearly and fall through (do not fail silently).
- Always run FFmpeg via `subprocess` list args with `shell=False` and unquoted Windows backslash paths.
- Probe `-encoders` at runtime (`libx264` → `libopenh264` → `h264_nvenc` → `h264_amf`); never assume `libx264` or `drawtext`.
- Capture uses `SceneViewer.flipbook()` with `outputToMPlay(False)` in `happrentice.exe` only — no MPlay, no `/out/opengl` ROP fallback.
- Allow all positive dimensions (default `1280x720`); pad odd MP4 dims with `-vf pad=ceil(iw/2)*2:ceil(ih/2)*2`.
- Bake optional frame-number overlay via Qt `QPainter` (top-left pill), never FFmpeg `drawtext`.
- Cancel/close must terminate (`terminate()` → 2s wait → `kill()` → reap), wait for worker thread exit, and delete partial `.mp4` + staging JPGs.
- Keep `player_ui.py` playback backed by a bounded `512 MiB` LRU `QImage` cache (display active frame as `QPixmap` only).

## Out of Scope
- Audio, color grading/LUTs, slate/text burn-in editor, USD/Alembic, MPlay reliance, MP4 decoding in player.

## Verification
- Unit + FFmpeg: `"C:\Program Files\Side Effects Software\Houdini 22.0.466\python313\python.exe" tests/run_ci.py --skip-hython`
- Offscreen Qt: `QT_QPA_PLATFORM=offscreen` (invoked by `tests/run_ci.py`)
- Houdini headless: `"C:\Program Files\Side Effects Software\Houdini 22.0.466\bin\hython.exe" tests/run_ci.py`
- Manual GUI check: launch `launch_panel.launch_panel()` in `happrentice.exe` and verify flipbook without MPlay.
