# widget-hints

Computer-vision Vimium-style keyboard hints for Omarchy / Hyprland.

Captures every active monitor in parallel with `grim` at full native resolution, detects interactive UI elements and text on GPU (no AT-SPI / accessibility tree required), and renders 1:1 overlays across all monitors. The focused monitor is scanned first so its hints appear and accept keyboard input immediately while other monitors stream in.

![Widget Hints preview](preview.png)

## Requirements

- Omarchy 4.5+ (Hyprland, omarchy-shell)
- `grim`, `wl-copy` (`wl-clipboard`), `notify-send`, `curl`, `tar`: all ship with Omarchy
- x86_64 Linux. An NVIDIA GPU (Pascal or newer) is optional; without one the daemon falls back to CPU.
- About 3 GB of disk space in `~/.local/share/mik.widget-hints` for the Python venv, the CUDA wheels, and the ONNX models, plus a uv download cache in the same folder that can grow to about 7 GB (`./run.sh destroy` removes it all)

`./run.sh setup` downloads the following. Everything installs into your home folder; nothing needs root or is installed system-wide.
- [uv](https://github.com/astral-sh/uv) 0.14.0, pinned and checked against its SHA-256
- Python 3.12.16 (via uv)
- From PyPI, installed from `requirements.lock`, which pins every package (transitive ones included) to one version and its sha256 hashes: `onnxruntime-gpu`, NVIDIA CUDA/cuDNN runtime wheels, `numpy`, `opencv-python-headless`, `rapidocr`. To change them, edit `requirements.in` and regenerate the lock with the command at the top of `requirements.lock`
- OmniParser v2 `icon_detect` weights (AGPL-3.0, 81 MB) as a [community ONNX export](https://huggingface.co/iaa2005/OmniParser-v2-icon-detect-ONNX) from Hugging Face, pinned and checked against its SHA-256, and the PP-OCRv5 models (via rapidocr)

## Install

```sh
omarchy plugin add https://github.com/Mik-813/widget-hints --enable
cd ~/.config/omarchy/plugins/mik.widget-hints
./run.sh setup             # one-time: venv + models
./run.sh service-install   # optional: keep the daemon warm across logins
```

Then add the keybindings to `~/.config/hypr/bindings.lua`:

```lua
o.bind("SUPER + CTRL + F", "Element hints", "omarchy-shell shell summon mik.widget-hints '{\"mode\":\"elements\"}'")
o.bind("SUPER + A", "Word hints (select text)", "omarchy-shell shell summon mik.widget-hints '{\"mode\":\"words\"}'")
```

## Usage

Press a binding, then type the hint letters shown over any target on any monitor. The focused monitor appears first and is immediately usable; hints on other monitors stream in as they finish without changing any labels already on screen. `Esc` dismisses all overlays. The daemon starts automatically the first time you summon the overlay.

## Removal

```sh
cd ~/.config/omarchy/plugins/mik.widget-hints
./run.sh destroy -y                    # stop the daemon, remove the systemd service, delete ~/.local/share/mik.widget-hints
omarchy plugin remove mik.widget-hints --yes
```

Then delete the two `o.bind(...)` lines from `~/.config/hypr/bindings.lua`.

## Models & Pipeline

- **Multi-monitor capture & streaming**:
  - Discovers all enabled monitors (focused monitor first) and captures them in parallel at full native resolution with `grim -o <output>`.
  - Runs icon and text detection at full 1:1 native pixel resolution (no downscaling to 1280/960 px; displays wider or taller than 1920 px are automatically split into overlapping native-resolution tiles and merged with NMS).
  - Assigns each monitor a disjoint prefix partition of the hint alphabet so labels are globally unique, prefix-free, and never shift when later monitors finish scanning.
  - Converts each monitor's physical pixel detections to monitor-local logical coordinates for rendering and global compositor coordinates for mixed-scale pointer actions.
- **UI Elements (`SUPER + CTRL + F`)**:
  - [OmniParser v2 `icon_detect`](https://huggingface.co/microsoft/OmniParser-v2.0) (YOLO11m ONNX, AGPL-3.0 weights) for buttons, icons, tabs, inputs, and controls.
  - [PaddleOCR PP-OCRv5 Mobile](https://github.com/PaddlePaddle/PaddleOCR) text detection (via `rapidocr`) unioned with icon boxes so clickable text links and menu items are always labeled.
  - Picking a hint on any monitor unmaps all overlays and clicks the target via Wayland `zwlr_virtual_pointer_v1` (hold `Shift` on the final key to hover without clicking).
- **Words & Text Selection (`SUPER + A`)**:
  - PP-OCRv5 Mobile text detection + fast vertical-projection word splitting produces instant word boxes across every monitor without waiting for full-screen OCR.
  - Picking a word on any monitor focuses word-selection mode on that monitor and starts lazy priority-queue OCR expanding outward from the selected line while you adjust the selection.
  - Vim motions (`hjkl`, `w`/`W`/`b`/`B`/`e`/`E`, `0`/`^`/`$`, `gg`/`G`, `v`/`V`, `o`) and arrows / `Shift + Arrows` adjust the selection; `Ctrl+C`, `y`/`Y`, or `Enter` copies the recognized text to the clipboard via `wl-copy`; `Esc` cancels and dismisses all overlays.

## Keybindings

Configured in `~/.config/hypr/bindings.lua`:

- `SUPER + CTRL + F` — Element hints (`{"mode":"elements"}`)
- `SUPER + A` — Word hints & text selection (`{"mode":"words"}`)

## Lifecycle (`./run.sh`)

All dependencies (`uv`, Python 3.12, venv, CUDA 12 / cuDNN 9.5 wheels, ONNX models) and logs live in `~/.local/share/mik.widget-hints` (override with `MIK_HINTS_HOME`); nothing is installed globally. They are kept out of the plugin folder on purpose: omarchy-shell watches it and reloads every plugin on any file write, so a venv, cache or log in there makes launches slow and restarts the shell.

```sh
./run.sh setup     # Download uv, Python 3.12, venv, and ONNX models
./run.sh service-install    # Keep hintsd warm via a systemd user service (recommended)
./run.sh service-uninstall  # Remove the service
./run.sh start     # Start the warm hintsd daemon (auto-started on first summon)
./run.sh stop      # Stop hintsd
./run.sh restart   # Restart hintsd
./run.sh status    # Check daemon status and active ONNX providers
./run.sh log       # Show recent daemon logs
./run.sh bench     # Benchmark capture + element/word/OCR latency
./run.sh destroy   # Remove the service and wipe ~/.local/share/mik.widget-hints (interactive confirm; -y to skip)
```
