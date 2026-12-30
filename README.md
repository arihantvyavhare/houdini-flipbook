<div align="center">

# Houdini Flipbook

**Fast, clutter-free viewport flipbooks and MP4 export for Houdini Apprentice — without launching MPlay.**

![Houdini 22.0 Apprentice](https://img.shields.io/badge/Houdini-22.0%20Apprentice-ff6b00)
![Windows](https://img.shields.io/badge/Platform-Windows-0078d4)
![Python 3.13 Stdlib](https://img.shields.io/badge/Python-3.13%20stdlib%20only-3776ab)
![Zero MPlay](https://img.shields.io/badge/MPlay-Not%20Required-2ea44f)

<br />

<img src="docs/assets/flipbook_demo.gif" alt="Rubber Toy and Pig Head flipbook captured directly from Houdini Apprentice without MPlay" width="760" />

*24-frame `1280×720` capture of Houdini's Rubber Toy & Pig Head (`hip/showcase_scene.hipnc`) with top-left frame numbers — captured and encoded directly to H.264 MP4 in **5.15 s** with zero MPlay popups.*

</div>

---

## Why Artists Use It

Standard viewport playblasts in Houdini spawn a separate **MPlay** window, consume extra memory, and still leave you converting sequences into video before posting to Slack, Discord, or ShotGrid/Flow. This tool replaces that loop with one compact dark panel right inside Houdini:

- **No MPlay popups** — captures straight from your active Scene View to disk and plays back immediately in the panel.
- **One-click MP4 or JPG Sequence** — encodes shareable H.264 (`yuv420p`) MP4s automatically using Houdini's built-in FFmpeg (or your own full FFmpeg build).
- **Optional frame-number burn-in** — stamps a crisp top-left frame pill onto JPGs and MP4s cleanly without needing FFmpeg's `drawtext` filter.
- **Smooth review controls** — Play/Pause, Loop, instant frame scrubbing, FPS override, cursor-anchored wheel zoom, middle-drag pan, Fit, 1:1, and Reset Zoom.
- **Cancel anytime** — background encoding never freezes Houdini; hitting **Cancel** or closing the window stops FFmpeg immediately and deletes partial files.
- **Zero extra installs** — pure plain-text Python using only Houdini's built-in libraries.

---

## Interface & Workflow

### Full Panel Overview
![Minimal dark-gray Houdini Flipbook UI loaded with Rubber Toy and Pig Head](docs/assets/ui_overview.png)

### Playback & Scrubbing
<img src="docs/assets/ui_playback_demo.gif" alt="Playback demo showing scrubber advancing from F1 to F24" width="780" />

### Cursor-Anchored Zoom, Clamped Pan & Reset
<img src="docs/assets/zoom_pan_demo.gif" alt="Zooming into Rubber Toy face, panning across to Pig Head, and resetting to Fit" width="780" />

---

## Quick Start (3 Steps)

### 1. Install the Houdini shelf button
Run once from PowerShell to add a **Flipbook** button to your Houdini 22.0 shelf (leaves all other shelves untouched):

```powershell
& "C:\Program Files\Side Effects Software\Houdini 22.0.466\python313\python.exe" scripts/install_shelf.py
```

*(Preview without writing files using `--dry-run`, or remove later with `--uninstall`.)*

### 2. Open your `.hipnc` scene and click **Flipbook**
Restart Houdini Apprentice (or reload shelves), make sure a **Scene View** pane is open, and click **Flipbook** on the shelf.

*(Or run manually in Houdini's Python Shell:)*
```python
import sys
sys.path.insert(0, r"C:\antigravity_test")
from scripts import launch_panel
launch_panel.launch_panel()
```

### 3. Capture & share
1. Set **Start / End**, **Size** (default `1280×720`), **FPS**, **Format** (`MP4` or `JPG Sequence`), and optional **Frame Overlay**.
2. Pick your **Output** path and click **Capture**.
3. Review immediately with **Play / Loop / Scrubber**, zoom in with the mouse wheel, middle-drag to pan, and click **Open Output Folder** when ready to share.

---

## Controls at a Glance

| Section | Controls | What They Do |
|---|---|---|
| **Capture / Save** | `Start`, `End`, `Size (W×H)`, `FPS`, `Format`, `Frame Overlay`, `Output`, `Browse...`, `Capture` | Captures from `SceneViewer.flipbook()` (`outputToMPlay(False)`), optionally bakes top-left frame numbers, saves JPGs or encodes H.264 MP4 in the background. |
| **Playback** | `Play` / `Pause`, `Loop`, scrubber slider, frame readout, `FPS` override | Plays back the loaded sequence at any override FPS with seamless looping or single-pass stop. |
| **Viewport** | `Fit`, `1:1`, mouse-wheel zoom, middle-drag pan, `Reset Zoom` | True physical-pixel `1:1` on HiDPI monitors, zoom anchored directly under the cursor, and clamped panning so the frame never drifts off-screen. |
| **Utility** | `Open Output Folder`, `Cancel`, status line + progress bar | Opens the target folder in Explorer, cancels an active encode cleanly, and displays live FFmpeg status, warnings, and progress. |

> **Tip:** If no FFmpeg binary is found on your machine, the panel clearly reports every path it checked — **JPG sequence capture and playback keep working normally.**

---

## Included Test Scenes

| Scene | Contents | Purpose |
|---|---|---|
| [`hip/showcase_scene.hipnc`](hip/showcase_scene.hipnc) | **Rubber Toy** (`12,874` pts) + **Pig Head** (`2,886` pts), `opdef:` built-in textures via `principledshader::2.0`, 3-point distant studio lighting (icons moved off-camera), matte charcoal ground, 24 loopable frames @ `24 fps` | README showcase GIFs, manual look-dev smoke testing, and MPlay benchmark |
| [`hip/test_scene.hipnc`](hip/test_scene.hipnc) | Bouncing polygon sphere + `/obj/cam1`, 15 frames @ `24 fps` | Lightweight automated CI and `happrentice.exe` end-to-end verification |

---

## Technical Specifications

### Architecture

```mermaid
flowchart LR
    H["happrentice.exe<br/>SceneViewer.flipbook()<br/>outputToMPlay(False)"] --> J["JPG Frames<br/>frame.$F4.jpg<br/>(optional QPainter pill)"]
    J --> C["FrameCache<br/>512 MiB LRU QImage<br/>(disk fallback)"]
    C --> V["FrameViewport<br/>HiDPI zoom & clamped pan<br/>active frame QPixmap"]
    J --> W["EncodeWorker (QThread)<br/>EncodeController"]
    W --> F["ffmpeg_encode.py (Qt-free)<br/>subprocess.Popen shell=False"]
    F --> M["H.264 MP4<br/>yuv420p, color_range=tv<br/>+faststart"]
```

### Folder Layout

```text
houdini-flipbook/
├── scripts/
│   ├── __init__.py
│   ├── capture.py         # .hipnc/config validation, flipbook capture, QPainter overlay, staging cleanup
│   ├── ffmpeg_encode.py   # Qt-free FFmpeg discovery, encoder probing, Popen runner, EncodeController
│   ├── player_ui.py       # Dark #2b2b2b Qt panel, FrameCache (LRU), FrameViewport, QThread encode worker
│   ├── launch_panel.py    # Singleton Houdini shelf launcher & standalone entrypoint
│   └── install_shelf.py   # Idempotent Houdini .shelf XML installer (--dry-run, --uninstall)
├── tests/
│   ├── __init__.py
│   ├── run_ci.py          # Stdlib CI runner (unit, hython, offscreen_qt, encode_e2e, peak_ram)
│   ├── run_e2e_goal.py    # Real happrentice.exe + hffprobe.exe end-to-end runner
│   └── metrics.json       # Last verified end-to-end metrics (passed: true)
├── hip/
│   ├── showcase_scene.hipnc  # 24-frame Rubber Toy & Pig Head studio showcase scene
│   └── test_scene.hipnc      # 15-frame bouncing-sphere CI scene
├── docs/assets/           # GIFs and UI overview screenshot
├── AGENTS.md              # Concise engineering invariants
└── BRIEF.md               # Design brief & settled architectural decisions
```

### Spec Table

| Component | Specification |
|---|---|
| **Target Environment** | Windows + Houdini 22.0.466 Apprentice (`.hipnc` only; `hython.exe`, `happrentice.exe`, Python 3.13) |
| **Dependencies** | **None** — plain-text Python 3.13 standard library only (no `pip` packages) |
| **Qt Binding Order** | `hutil.Qt` → `PySide6` → `PySide2` (PySide6/PySide2 enum & event compatibility handled internally) |
| **FFmpeg Discovery** | `PDG_FFMPEG` (file or dir; invalid/broken warns & falls through) → `$HFS/bin/hffmpeg.exe` (or `ffmpeg.exe`) → system `PATH` |
| **Subprocess Execution** | `subprocess.Popen(list_args, shell=False, stdin=DEVNULL, stdout=DEVNULL, stderr=PIPE, creationflags=CREATE_NO_WINDOW \| CREATE_NEW_PROCESS_GROUP)`; unquoted Windows backslash paths (spaces fully supported) |
| **Encoder Probing** | Runtime `-hide_banner -encoders` check in priority order: `libx264` (`-crf 20 -preset veryfast`) → `libopenh264` / `h264_nvenc` / `h264_amf` (`-b:v 4M`) |
| **Color / Odd Dimensions** | `-vf pad=ceil(iw/2)*2:ceil(ih/2)*2 -pix_fmt yuv420p -color_range tv -movflags +faststart` — pads odd dims by 1 px without cropping and converts Houdini's full-range JPEG `yuvj420p` to standard broadcast-compatible `yuv420p` (`color_range=tv`) |
| **Frame-Number Overlay** | Baked via Qt `QPainter` (top-left white monospace text on dark translucent pill) — zero dependency on FFmpeg's `drawtext` filter |
| **Playback Memory Model** | Bounded `512 MiB` CPU-RAM LRU `QImage` cache with automatic disk reload; converts only the active frame to `QPixmap` |
| **HiDPI Viewport Math** | `effective_scale = zoom_factor / devicePixelRatioF()` (`1:1` = exact physical pixels at 125%–200% Windows scaling), cursor-anchored zoom drift `0.0 px`, `abs(draw - view) / 2` pan clamping, dynamic DPR resync |
| **Thread & Cancel Safety** | `EncodeWorker(QThread)` uses `parent=None`, fresh `EncodeController` per job, explicit `Qt.QueuedConnection` signals (never mutates widgets off-thread, never calls `QThread.terminate()`). Cancel / `closeEvent` executes `terminate()` → 2 s wait → `taskkill /T /F` + `kill()` → bounded reap, then deletes partial `.mp4` and staging JPGs |
| **Staging Lifecycle** | MP4 staging JPGs stay alive after a successful encode so the clip plays immediately; deleted on next capture, cancel, failure, or window close |

---

## Performance Matrix

Measured on Windows with **Houdini 22.0.466 Apprentice** and built-in **`hffmpeg.exe` (`libopenh264`)** (no third-party FFmpeg required).

### Showcase Benchmark (`hip/showcase_scene.hipnc` — 24 frames @ `1280×720`, Rubber Toy + Pig Head)

| Stage / Metric | Measured Value | Throughput / Notes |
|---|---|---|
| Viewport capture (`outputToMPlay(False)`, clean JPG) | **4.696 s** | `5.11 fps` (15,760 scene vertices + textured HQ shading) |
| `QPainter` frame-number overlay (24 frames) | **0.295 s** | `12.3 ms / frame` |
| H.264 MP4 encode (`hffmpeg.exe`, `libopenh264`, `yuv420p`) | **0.156 s** | **`153.8 fps`** |
| **Total (Capture → Overlay → Shareable MP4)** | **5.147 s** | Zero MPlay processes spawned |
| Clean JPG sequence size (24 frames) | **3.36 MiB** (`3,526,021 B`) | ~143 KiB/frame |
| Overlaid JPG sequence size (24 frames) | **1.79 MiB** (`1,879,545 B`) | Re-saved at JPG Q95 |
| Final H.264 MP4 size (`1280×720`, `24 fps`) | **465.9 KiB** (`477,094 B`) | **7.4× smaller** than clean JPG sequence |
| Player `FrameCache` footprint (24 frames @ `1280×720`) | **~84.4 MiB** | `16.5%` of `512 MiB` LRU cap |
| `houdini.exe` `PeakWorkingSetSize` | **2,524.5 MiB** (`2.47 GiB`) | Well under `7.0 GiB` budget |

### End-to-End CI & Goal Runner (`tests/metrics.json` + `tests/run_ci.py`)

| Suite / Stage | Status | Time | Key Measurement |
|---|---|---|---|
| `1_hython_hip_scene` (`test_scene.hipnc`, 15f) | PASS | `5.184 s` | `58,616 B`, `1–15`, `24 fps` |
| `2_happrentice_flipbook` (`1280×720` JPG, no MPlay) | PASS | `23.54 s` | Cold launch → capture → clean `hou.exit(0)`, peak `2,406.92 MiB` |
| `3_ffmpeg_encode` (normal + spaced paths, `hffprobe`) | PASS | `0.45 s` | `h264`, `yuv420p`, `1280×720`, `15` frames, `0.625 s`, `68,728 B` |
| `4_player_ui_offscreen` (`hutil.Qt`) | PASS | `0.136 s` | Scrub, play/pause, zoom/pan/reset, anchor drift `[0.0, 0.0] px` |
| `5_peak_ram` (`ctypes` `PeakWorkingSetSize`) | PASS | — | Runner `508.18 MiB`, `happrentice.exe` `2,406.92 MiB` (`< 7.0 GiB`) |
| `tests/run_ci.py` (5 stages in `hython.exe`) | **5/5 PASS** | `4.06 s` | Odd `853×481` encode, cancel PID reap, HiDPI matrix, `521.0 MiB` peak |

---

## Quantitative Comparison: Houdini Flipbook Tool vs. Houdini MPlay

Both runs executed sequentially inside the **exact same `happrentice.exe` session** on `hip/showcase_scene.hipnc` (**24 frames, `1280×720`, `24 fps`**, Rubber Toy `12,874` pts + Pig Head `2,886` pts, smooth HQ shading with textures):

| Metric | Houdini Flipbook Tool (This Repo) | Native Houdini MPlay Flipbook | Delta / Advantage |
|---|---|---|---|
| **Capture time (24f @ `1280×720`)** | **4.696 s** | **10.175 s** | **2.17× faster** capture (`-5.48 s`) |
| **Total time to shareable H.264 MP4** | **5.147 s** *(incl. overlay + encode)* | N/A *(manual export required)* | **1.98× faster** than MPlay capture alone |
| **Extra viewer process spawned** | **0** (`mplay_pids_spawned: []`) | **1** (`mplay.exe`) | No external window/IPC overhead |
| **Viewer process peak RAM (`mplay.exe` vs `FrameCache`)** | **~84.4 MiB** *(strict `512 MiB` LRU cap)* | **689.0 MiB** (`722,518,016 B` measured) | **8.2× less RAM** on 24f; bounded on 1,000+ frames |
| **24-frame output size (ready to share)** | **465.9 KiB** (`.mp4`) / **3.36 MiB** (`.jpg`) | Volatile RAM only *(no file saved)* | Instant Slack/Discord/review upload |
| **MP4 encoding (`h264`, `yuv420p`, `color_range=tv`)** | Built-in (`0.156 s`, `153.8 fps`) | Manual via `File → Save As` / external tool | Automatic, zero format surprises |
| **Optional frame-number burn-in** | Built-in Qt `QPainter` (`0.295 s`) | Not automatic on export | Works without FFmpeg `drawtext` |
| **HiDPI `1:1` + cursor zoom + clamped pan** | Built-in (`0.0 px` drift across DPR 1.0–2.0) | Separate window | Consistent inside Houdini |
| **Mid-encode cancel & temp cleanup** | `terminate` → 2 s → tree-kill → reap + unlink | Manual close/cleanup | Zero zombie processes or partial MP4s |
| **RAM ceiling on 1,000-frame `1280×720` shot** | **Capped at 512 MiB** (LRU disk reload) | Unbounded (~**3.5 GiB** raw RGBA + overhead) | Safe on 16 GB Windows laptops |

> *Note on benchmark methodology:* MPlay capture timing includes spawning and transferring 24 frames to `mplay.exe` (`outputToMPlay(True)`). `mplay.exe` peak RAM was measured directly via Windows `K32GetProcessMemoryInfo` (`PeakWorkingSetSize`) ~1.5 s after transfer completed; MPlay was cleanly terminated afterward.

---

## Verification & CI Commands

```powershell
# Full headless Houdini suite (unit, hython, offscreen Qt, odd-dim encode/cancel, peak RAM)
& "C:\Program Files\Side Effects Software\Houdini 22.0.466\bin\hython.exe" tests/run_ci.py

# Fast Python-only suite (skip hython)
& "C:\Program Files\Side Effects Software\Houdini 22.0.466\python313\python.exe" tests/run_ci.py --skip-hython

# End-to-end disposable happrentice.exe + hffprobe.exe goal verification (writes tests/metrics.json)
& "C:\Program Files\Side Effects Software\Houdini 22.0.466\bin\hython.exe" tests/run_e2e_goal.py

# Install / preview / remove Houdini shelf button
& "C:\Program Files\Side Effects Software\Houdini 22.0.466\python313\python.exe" scripts/install_shelf.py --dry-run
```

---

## Out of Scope & Notes

- **Intentionally out of scope:** audio tracks, color grading/LUTs, slate/text burn-in editor, USD/Alembic export, MPlay reliance, and MP4 decoding inside the player (playback is JPG-sequence backed).
- **Resolution note:** Default resolution is `1280×720`. The tool intentionally accepts all positive dimensions and pads odd widths/heights by 1 px during MP4 encoding (`-vf pad=ceil(iw/2)*2:ceil(ih/2)*2`). Houdini Apprentice applies its own watermark on viewport captures.
- **External FFmpeg:** To prefer a full FFmpeg build (e.g., with `libx264`) over Houdini's built-in `hffmpeg.exe`, set `PDG_FFMPEG` to its executable path. If `PDG_FFMPEG` is broken or missing, the tool warns clearly and falls back automatically.
