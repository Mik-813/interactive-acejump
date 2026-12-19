# interactive-acejump

Computer-vision Vimium-style keyboard hints for Omarchy / Hyprland.

Captures the focused window with `grim`, detects interactive UI elements and text in under 0.25s on GPU (no AT-SPI / accessibility tree required), and renders a 1:1 overlay anchored to the target window.

## Models & Pipeline

- **UI Elements (`SUPER + CTRL + F`)**:
  - [OmniParser v2 `icon_detect`](https://huggingface.co/microsoft/OmniParser-v2.0) (YOLOv8 ONNX, AGPL-3.0 weights) for buttons, icons, tabs, inputs, and controls.
  - [PaddleOCR PP-OCRv5 Mobile](https://github.com/PaddlePaddle/PaddleOCR) text detection (via `rapidocr`) unioned with icon boxes so clickable text links and menu items are always labeled.
  - Picking a hint unmaps the overlay and clicks the target via Wayland `zwlr_virtual_pointer_v1` (hold `Shift` on the final key to hover without clicking).
- **Words & Text Selection (`SUPER + A`)**:
  - PP-OCRv5 Mobile text detection + fast vertical-projection word splitting produces instant word boxes without waiting for full-screen OCR.
  - Picking a word enters selection mode and starts lazy priority-queue OCR expanding outward from the selected line while you adjust the selection.
  - `Shift + Arrows` / `Shift + h/j/k/l` / `Shift + Home/End` extend the selection; plain arrows move the cursor; `Ctrl+C`, `y`, or `Enter` copies the recognized text to the clipboard via `wl-copy`; `Esc` cancels.

## Keybindings

Configured in `~/.config/hypr/bindings.lua`:

- `SUPER + CTRL + F` — Element hints (`{"mode":"elements"}`)
- `SUPER + A` — Word hints & text selection (`{"mode":"words"}`)

## Lifecycle (`./run.sh`)

All dependencies (`uv`, Python 3.12, `.venv`, CUDA 12 / cuDNN 9.5 wheels, and ONNX models) live inside this plugin directory—nothing is installed globally.

```sh
./run.sh setup     # Download uv, Python 3.12, .venv, and ONNX models
./run.sh start     # Start the warm hintsd daemon (auto-started on first summon)
./run.sh stop      # Stop hintsd
./run.sh restart   # Restart hintsd
./run.sh status    # Check daemon status and active ONNX providers
./run.sh log       # Show recent daemon logs
./run.sh bench     # Benchmark capture + element/word/OCR latency
./run.sh destroy   # Wipe .venv, .runtime, and models (interactive confirm; -y to skip)
```

> **Note:** If you previously enabled AT-SPI environment variables (`ACCESSIBILITY_ENABLED`, `QT_LINUX_ACCESSIBILITY_ALWAYS_ON`, etc.) in `~/.config/hypr/hyprland.lua` for the old version of this plugin, they are no longer needed and can be safely removed.
