# Houdini Flipbook + FFmpeg Tool — Project Brief

Lightweight, plain-text Python flipbook capture, playback, and MP4 encoding tool for **Windows + Houdini Apprentice** (`.hipnc` only). Zero third-party Python dependencies.

## Environment Notes (Verified Locally)
- **Houdini**: `C:\Program Files\Side Effects Software\Houdini 22.0.466` (`hython.exe`, `happrentice.exe`, Python 3.13, `hutil/Qt.py`).
- **Built-in FFmpeg**: `$HFS\bin\hffmpeg.exe` (`sidefx_7.1.0-5`) — includes `libopenh264`, `h264_nvenc`, `h264_amf`, `libsvtav1`, `libvpx-vp9`, `mjpeg`. Does **not** include `libx264`, `mpeg4`, or `drawtext`.
- **Optional external FFmpeg**: e.g. `C:\softwares\ffmpeg-6.1.1-full_build\bin\ffmpeg.exe` may be supplied by the user via `PDG_FFMPEG` or system `PATH` (never hardcoded).

## Minimal Controls
- **Capture / Save**: frame range (`start`, `end`), resolution (default `1280x720`, all positive dimensions allowed), FPS, output path + browse, format (`MP4` or `JPG Sequence`), optional frame-number overlay toggle, `Capture` button.
- **Playback**: `Play`/`Pause`, `Loop`, frame scrubber (`QSlider`) + frame readout, `FPS` override.
- **Viewport**: `Fit`, `1:1`, mouse-wheel zoom anchored at cursor, middle-drag pan, `Reset Zoom`.
- **Utility**: `Open Output Folder`, `Cancel Encode`.

## Out of Scope
- Audio, color grading/LUTs, slate/text burn-in editor, USD/Alembic, MPlay reliance, MP4 decoding inside the player.

## Settled Design Decisions
1. **Capture strategy**
   - Always use `SceneViewer.flipbook()` with `outputToMPlay(False)` writing JPG frames (`frame.$F4.jpg`) inside `happrentice.exe` only.
   - **No `/out/opengl` ROP fallback**; headless `hython.exe` CI uses synthetic `QImage` frames.
   - For MP4 mode, capture JPGs to a staging directory and encode from those JPGs. The player strictly loads current-session / JPG sequences (no MP4 decoder).
   - Optional frame-number overlay is baked onto JPGs (staging JPGs for MP4, output JPGs for JPG mode) via Qt `QPainter` in the **top-left corner** (small white monospace text on a dark translucent pill) — zero `drawtext` dependency.
2. **Playback memory model & staging lifetime**
   - Bounded LRU cache of `QImage` in CPU RAM (**512 MiB cap**, ~145 frames @ `1280x720`) with disk fallback; convert only the active frame to `QPixmap` for display.
   - MP4 staging JPGs remain alive after a successful encode so the just-encoded clip stays immediately playable/scrubbable. Delete staging JPGs on new capture, window close, or encode failure/cancel.
3. **Dimensions & FFmpeg discovery / errors**
   - Allow all positive dimensions (default `1280x720`). For MP4 encoding (`yuv420p`), apply `-vf pad=ceil(iw/2)*2:ceil(ih/2)*2` (1 px pad only when odd; no-op for even dimensions).
   - Discovery order: `PDG_FFMPEG` (file or dir) → `$HFS/bin/hffmpeg.exe` (then `ffmpeg.exe`) → system `PATH` (`ffmpeg`, then `hffmpeg`).
   - If `PDG_FFMPEG` is set but invalid/broken, **warn clearly and fall through** to Houdini built-in FFmpeg → system `PATH`.
   - If no valid FFmpeg or H.264 encoder is found, JPG capture and playback continue working normally; report all checked paths clearly and error only on MP4 capture/encode.
4. **Non-blocking encoding & cancel cleanup**
   - Use a `QThread` worker calling pure-stdlib `subprocess.Popen(shell=False)` in `ffmpeg_encode.py` (single Qt-free encode path for UI, `hython`, and CI).
   - On `Cancel Encode` or failure: `terminate()` → wait up to 2 s → `kill()` → reap process, then delete partial `.mp4` and staging JPGs.
   - On window `closeEvent` during an active encode: auto-cancel, wait up to ~3 s (then `kill()`), join worker thread, and delete partial `.mp4` + staging JPGs before closing.
5. **Documentation split**
   - `AGENTS.md` (<35 lines): operational guardrails, invariants, verification commands, pointer here.
   - `BRIEF.md`: full specification, decisions, interfaces, and acceptance tests.

## Folder Layout
```text
c:\antigravity_test\
├── AGENTS.md
├── BRIEF.md
├── scripts/
│   ├── __init__.py
│   ├── capture.py         # .hipnc/config validation, flipbook capture, QPainter overlay, staging cleanup
│   ├── ffmpeg_encode.py   # Qt-free FFmpeg discovery, encoder probing, list-arg Popen, EncodeController
│   ├── player_ui.py       # Qt loader, LRU cache, FrameViewport, FlipbookPlayerWindow, QThread worker
│   ├── launch_panel.py    # Houdini shelf / standalone singleton launcher
│   └── install_shelf.py   # Idempotent Houdini .shelf XML installer
├── tests/
│   ├── __init__.py
│   └── run_ci.py          # Stdlib runner: unit, hython, offscreen Qt, encode_e2e, peak_ram
├── hip/
│   └── test_scene.hipnc   # Minimal Apprentice test scene (created during implementation)
└── previs/                # Default output folder for JPG sequences and MP4s
```

## Module Interfaces

### `scripts/capture.py`
- `CaptureError(RuntimeError)`
- `CaptureConfig` dataclass: `start_frame`, `end_frame`, `step=1`, `width=1280`, `height=720`, `fps=24.0`, `output_path: Path`, `output_format: Literal["mp4", "jpg"] = "mp4"`, `frame_overlay=False`, `camera_path: str | None = None`
- `validate_hipnc(hip_path: Path) -> Path` — enforces `.hipnc` suffix.
- `validate_config(cfg: CaptureConfig) -> None` — enforces `start_frame <= end_frame`, `step >= 1`, `fps > 0`, `width >= 1`, `height >= 1`, `output_format in {"mp4", "jpg"}`.
- `build_frame_patterns(output_dir: Path, stem: str = "frame") -> tuple[str, str]` — `(houdini_$F4_pattern, ffmpeg_%04d_pattern)` with unquoted Windows backslash paths.
- `expected_frame_paths(output_dir: Path, start: int, end: int, step: int = 1, stem: str = "frame") -> list[Path]`
- `apply_frame_overlay(frame_paths: list[Path], start_frame: int, step: int = 1) -> None` — top-left white monospace pill via Qt `QPainter`.
- `capture_frames(cfg: CaptureConfig, staging_dir: Path | None = None, cancel_event: threading.Event | None = None) -> list[Path]` — uses `SceneViewer.flipbook()` with `outputToMPlay(False)` when `hou.isUIAvailable()` is `True`; raises clear `CaptureError` in headless `hython` or outside Houdini (no `/out/opengl` ROP).
- `cleanup_staging(staging_dir: Path | None) -> None`

### `scripts/ffmpeg_encode.py` (Qt-free, stdlib only)
- Errors: `FFmpegNotFoundError`, `EncodeError`, `EncodeCancelledError`
- `discover_ffmpeg(hfs_hint: str | Path | None = None, warnings: list[str] | None = None) -> Path`
  - Strict order: `PDG_FFMPEG` → `$HFS/bin/hffmpeg.exe` (`ffmpeg.exe`) → `PATH`.
  - Records warning and falls through if `PDG_FFMPEG` is invalid/broken.
- `probe_h264_encoder(ffmpeg_exe: Path) -> str`
  - Runs `[str(ffmpeg_exe), "-hide_banner", "-encoders"]` with `shell=False`; selects first available in `("libx264", "libopenh264", "h264_nvenc", "h264_amf")`.
- `build_encode_command(ffmpeg_exe: Path, input_pattern: str, output_mp4: Path, fps: float, start_number: int, encoder: str) -> list[str]`
  - Raw unquoted Windows backslash paths, `-y -hide_banner -framerate <fps> -start_number <start> -i <pattern> -an`.
  - Rate control: `libx264` uses `-crf 20 -preset veryfast`; `libopenh264`/`h264_nvenc`/`h264_amf` use `-b:v 4M`.
  - Always includes `-vf pad=ceil(iw/2)*2:ceil(ih/2)*2 -pix_fmt yuv420p -movflags +faststart <output_mp4>`.
- `EncodeController` — thread-safe cancel event + active `Popen` handle; `cancel(timeout: float = 2.0)` calls `terminate()` → wait → `kill()` → reap.
- `encode_mp4(ffmpeg_exe: Path, input_pattern: str, output_mp4: Path, fps: float, start_number: int, encoder: str | None = None, on_progress: Callable[[int], None] | None = None, controller: EncodeController | None = None) -> Path`
  - `subprocess.Popen(cmd, shell=False, stdout=PIPE, stderr=PIPE, text=True, creationflags=CREATE_NO_WINDOW)`.
  - Parses stderr `frame=` progress; on cancel/failure reaps process and removes partial `.mp4`.

### `scripts/player_ui.py`
- `load_qt() -> tuple[Any, Any, Any, str]` — strict order: `hutil.Qt` → `PySide6` → `PySide2`.
- `FrameCache` — bounded LRU `QImage` cache (`max_bytes = 512 * 1024 * 1024`) with disk fallback.
- `FrameViewport` — `set_image()`, `fit_to_view()`, `set_zoom_1to1()`, `reset_zoom()`, `zoom_at(view_pos, factor)`, middle-drag pan; exposes `zoom_factor`, `pan_offset`, `view_mode`.
- `FlipbookPlayerWindow` — minimal Capture/Save, Playback, Viewport, and Utility controls; `load_sequence()`, `set_frame()`, `toggle_play()`, `set_loop()`, `set_fps_override()`, `start_encode()` (via `QThread`), `cancel_encode()`, `open_output_folder()`, safe `closeEvent` (auto-cancel, wait up to ~3 s, cleanup staging).
- `launch(parent=None) -> FlipbookPlayerWindow`

### `tests/run_ci.py`
- Stdlib runner supporting `--skip-hython`, `--generate-hip`, and `--ffmpeg-path`.
- Stages: `unit`, `hython` (generates 15-frame bouncing-sphere `hip/test_scene.hipnc`, checks `hutil.Qt`, `$HFS\bin\hffmpeg.exe`, headless `CaptureError`, overlay + MP4), `offscreen_qt` (`QT_QPA_PLATFORM=offscreen`), `encode_e2e` (odd `853x481` JPG sequence in path with spaces → MP4 + mid-encode cancel cleanup), `peak_ram` (Windows `ctypes` `PeakWorkingSetSize < 7.0 GiB`).
- Exits `0` only if all executed stages pass.

## Acceptance Tests

### A. Pure Python & FFmpeg (`test_capture.py`, `test_ffmpeg.py`, `encode_e2e`)
1. `validate_hipnc` accepts `.hipnc` and rejects `.hip`/`.hiplc`.
2. `validate_config` defaults to `1280x720`, allows all positive dimensions (including `> 1280x720` and odd values like `853x481`), and rejects `0`/negative dims, inverted range, and `fps <= 0`.
3. `discover_ffmpeg` follows `PDG_FFMPEG` → `$HFS/bin/hffmpeg.exe` → `PATH`; invalid/broken `PDG_FFMPEG` emits a warning and falls through; total failure raises `FFmpegNotFoundError` listing all checked locations.
4. `build_encode_command` returns unquoted `list[str]` with spaces/backslashes preserved, `shell=False`, and `-vf pad=ceil(iw/2)*2:ceil(ih/2)*2`; selects `-crf` for `libx264` and `-b:v` for `libopenh264`.
5. Synthetic `encode_e2e` encodes an odd-dimension JPG sequence (e.g. `853x481`) inside a path with spaces into a valid non-empty `.mp4`.
6. Mid-encode `EncodeController.cancel()` raises `EncodeCancelledError`, terminates FFmpeg cleanly (no orphan process), and removes the partial `.mp4` and staging JPGs.

### B. `hython` Verification (`tests/test_hython.py`)
1. `hou.applicationVersion()` succeeds, `hou.isUIAvailable()` is `False`, and `player_ui.load_qt()` resolves `hutil.Qt`.
2. `discover_ffmpeg()` with `PDG_FFMPEG` unset resolves `$HFS\bin\hffmpeg.exe`, and `probe_h264_encoder()` returns a usable encoder (`libopenh264` on Houdini 22.0.466).
3. Loads `hip/test_scene.hipnc` cleanly via `hou.hipFile.load()`.
4. `capture_frames()` in headless `hython` fails loudly with a clear `CaptureError` stating `SceneViewer.flipbook()` requires `happrentice.exe` (no `/out/opengl` fallback).
5. Synthetic `QImage` JPG sequence + `apply_frame_overlay()` + `encode_mp4()` succeeds in `hython`.
6. *(Manual smoke check in `happrentice.exe`)*: `SceneViewer.flipbook()` writes JPGs directly with MPlay disabled, plays back, encodes MP4, and cleans staging on next capture/close.

### C. Offscreen Qt (`tests/test_player_ui.py` with `QT_QPA_PLATFORM=offscreen`)
1. Window constructs with only the minimal controls listed above and defaults to `1280x720`.
2. Viewport: `Fit` scales down (`zoom_factor < 1.0`), `1:1` sets `zoom_factor == 1.0`, cursor-anchored wheel zoom keeps the image point under cursor within 1 px, middle-drag updates `pan_offset`, `Reset Zoom` restores fit.
3. Playback: scrubber matches loaded frame count, scrubbing updates index, `Play` advances using `FPS` override, `Pause` stops, `Loop=True` wraps, `Loop=False` stops at end.
4. `FrameCache` respects `512 MiB` byte cap via LRU eviction and reloads evicted frames from disk.
5. `apply_frame_overlay()` draws distinct pixels in the top-left corner and leaves the rest untouched.
6. `Open Output Folder` invokes OS opener with target parent dir (mocked); `Cancel Encode` is disabled when idle, enabled during encode, cancels worker + deletes partial `.mp4` and staging JPGs.
7. Closing the window during an active encode auto-cancels, waits for worker exit, and cleans up staging JPGs.
8. Missing FFmpeg leaves JPG capture and playback usable and surfaces checked paths clearly.
