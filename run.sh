#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
RUNTIME_DIR="$ROOT_DIR/.runtime"
UV_BIN="$RUNTIME_DIR/bin/uv"
VENV_DIR="$ROOT_DIR/.venv"
PYTHON_BIN="$VENV_DIR/bin/python"
MODELS_DIR="$ROOT_DIR/models"
LOG_FILE="$RUNTIME_DIR/hintsd.log"
PID_FILE="$RUNTIME_DIR/hintsd.pid"
SOCK_PATH="${XDG_RUNTIME_DIR:-/tmp}/mik-widget-hints.sock"

ICON_DETECT_URL="https://huggingface.co/onnx-community/OmniParser-icon_detect/resolve/main/onnx/model.onnx"
ICON_DETECT_PATH="$MODELS_DIR/icon_detect.onnx"

export UV_CACHE_DIR="$RUNTIME_DIR/cache"
export UV_PYTHON_INSTALL_DIR="$RUNTIME_DIR/python"
export UV_PYTHON_PREFERENCE="only-managed"
export XDG_CACHE_HOME="$RUNTIME_DIR/xdg-cache"
export HF_HOME="$RUNTIME_DIR/hf"

info() { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33mWARN:\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[1;31mERR:\033[0m %s\n' "$*" >&2; exit 1; }

is_running() {
  [ -f "$PID_FILE" ] || return 1
  local pid
  pid="$(cat "$PID_FILE" 2>/dev/null || true)"
  [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null
}

ensure_uv() {
  if [ -x "$UV_BIN" ]; then
    return 0
  fi
  info "Downloading standalone uv into .runtime/bin..."
  mkdir -p "$RUNTIME_DIR/bin"
  curl -fsSL https://github.com/astral-sh/uv/releases/latest/download/uv-x86_64-unknown-linux-gnu.tar.gz \
    | tar -xz -C "$RUNTIME_DIR/bin" --strip-components=1
}

cmd_setup() {
  mkdir -p "$RUNTIME_DIR" "$MODELS_DIR"
  ensure_uv

  if [ ! -x "$PYTHON_BIN" ]; then
    info "Creating isolated Python 3.12 environment in .venv..."
    "$UV_BIN" venv -q --python 3.12 "$VENV_DIR"
  fi

  info "Installing CV & OCR dependencies (CUDA 12 + cuDNN 9.5 for Pascal+ GPUs, CPU fallback)..."
  "$UV_BIN" pip install -q --python "$PYTHON_BIN" \
    "onnxruntime-gpu==1.22.*" \
    "nvidia-cudnn-cu12==9.5.*" \
    "nvidia-cublas-cu12==12.6.*" \
    "nvidia-cuda-runtime-cu12" \
    "nvidia-cufft-cu12" \
    "nvidia-curand-cu12" \
    "nvidia-cuda-nvrtc-cu12" \
    "numpy" \
    "opencv-python-headless" \
    "rapidocr"

  if [ ! -f "$ICON_DETECT_PATH" ]; then
    info "Downloading OmniParser v2 icon_detect ONNX model..."
    curl -fsSL -o "$ICON_DETECT_PATH.tmp" "$ICON_DETECT_URL"
    mv "$ICON_DETECT_PATH.tmp" "$ICON_DETECT_PATH"
  fi

  info "Pre-fetching RapidOCR PP-OCRv5 mobile det & rec models..."
  "$PYTHON_BIN" -c "
import os
os.environ['XDG_CACHE_HOME'] = '$RUNTIME_DIR/xdg-cache'
import onnxruntime as ort
try:
    ort.preload_dlls()
except Exception:
    pass
from rapidocr import RapidOCR, ModelType, OCRVersion
ocr = RapidOCR(params={
    'EngineConfig.onnxruntime.use_cuda': True,
    'Det.ocr_version': OCRVersion.PPOCRV5,
    'Det.model_type': ModelType.MOBILE,
    'Rec.ocr_version': OCRVersion.PPOCRV5,
    'Rec.model_type': ModelType.MOBILE,
    'Global.use_cls': False,
})
import numpy as np
dummy = np.full((64, 128, 3), 255, dtype=np.uint8)
ocr(dummy, use_det=True, use_cls=False, use_rec=False)
ocr(dummy, use_det=False, use_cls=False, use_rec=True)
print('Det providers:', ocr.text_det.session.session.get_providers())
print('Rec providers:', ocr.text_rec.session.session.get_providers())
"
  info "Setup complete. Start the daemon with: ./run.sh start"
}

cmd_start() {
  if [ ! -x "$PYTHON_BIN" ] || [ ! -f "$ICON_DETECT_PATH" ]; then
    die "Environment not set up yet. Run: ./run.sh setup"
  fi
  if is_running; then
    info "hintsd already running (pid $(cat "$PID_FILE"), socket $SOCK_PATH)"
    return 0
  fi
  mkdir -p "$RUNTIME_DIR"
  rm -f "$SOCK_PATH"
  info "Starting hintsd daemon..."
  nohup "$PYTHON_BIN" -u -m daemon.hintsd --socket "$SOCK_PATH" --models-dir "$MODELS_DIR" \
    >>"$LOG_FILE" 2>&1 </dev/null &
  local pid=$!
  echo "$pid" >"$PID_FILE"

  # Wait up to 20s for socket to become responsive
  for _ in $(seq 1 100); do
    if ! kill -0 "$pid" 2>/dev/null; then
      rm -f "$PID_FILE"
      tail -n 30 "$LOG_FILE" >&2 || true
      die "hintsd exited during startup (see $LOG_FILE)"
    fi
    if [ -S "$SOCK_PATH" ]; then
      info "hintsd ready (pid $pid, socket $SOCK_PATH)"
      return 0
    fi
    sleep 0.2
  done
  warn "hintsd started (pid $pid) but socket not ready yet; check ./run.sh log"
}

cmd_stop() {
  if is_running; then
    local pid
    pid="$(cat "$PID_FILE")"
    info "Stopping hintsd (pid $pid)..."
    kill "$pid" 2>/dev/null || true
    for _ in $(seq 1 30); do
      kill -0 "$pid" 2>/dev/null || break
      sleep 0.1
    done
    if kill -0 "$pid" 2>/dev/null; then
      kill -9 "$pid" 2>/dev/null || true
    fi
  else
    info "hintsd is not running."
  fi
  rm -f "$PID_FILE" "$SOCK_PATH"
}

cmd_restart() {
  cmd_stop
  cmd_start
}

cmd_status() {
  if is_running; then
    local pid
    pid="$(cat "$PID_FILE")"
    printf 'hintsd: running (pid %s, socket %s)\n' "$pid" "$SOCK_PATH"
    if [ -S "$SOCK_PATH" ] && [ -x "$PYTHON_BIN" ]; then
      "$PYTHON_BIN" -m daemon.client ping || true
    fi
  else
    printf 'hintsd: stopped\n'
    return 1
  fi
}

cmd_log() {
  if [ ! -f "$LOG_FILE" ]; then
    info "No log file yet ($LOG_FILE)"
    return 0
  fi
  if [ "${1:-}" = "-f" ]; then
    tail -f "$LOG_FILE"
  else
    tail -n "${1:-50}" "$LOG_FILE"
  fi
}

cmd_bench() {
  if [ ! -x "$PYTHON_BIN" ] || [ ! -f "$ICON_DETECT_PATH" ]; then
    die "Environment not set up yet. Run: ./run.sh setup"
  fi
  "$PYTHON_BIN" -m daemon.bench --models-dir "$MODELS_DIR" "$@"
}

cmd_destroy() {
  local yes=0
  for arg in "$@"; do
    case "$arg" in
      -y|--yes) yes=1 ;;
    esac
  done
  if [ "$yes" -ne 1 ]; then
    if [ ! -t 0 ]; then
      die "Refusing to destroy non-interactively without --yes"
    fi
    printf "This will stop hintsd and permanently remove .venv/, .runtime/, and models/.\n"
    printf "Type 'destroy' to continue: "
    local confirm=""
    read -r confirm
    if [ "$confirm" != "destroy" ]; then
      info "Aborted."
      exit 1
    fi
  fi
  cmd_stop
  info "Removing .venv/, .runtime/, and models/..."
  rm -rf "$VENV_DIR" "$RUNTIME_DIR" "$MODELS_DIR"
  info "Clean! Nothing left behind."
}

cmd_help() {
  cat <<'EOF'
mik.widget-hints — Vision-based desktop hints runner

Usage: ./run.sh <command> [args]

Commands:
  setup          Create isolated Python env (.venv) and download CV/OCR models
  start          Start the warm hintsd daemon (GPU CUDA with CPU fallback)
  stop           Stop the hintsd daemon
  restart        Restart the hintsd daemon
  status         Show daemon status and loaded providers
  log [N|-f]     Show last N lines (default 50) or follow (-f) daemon log
  bench [img]    Benchmark capture, element detection, text det & lazy OCR
  destroy [-y]   Stop daemon and wipe .venv/, .runtime/, and models/
  help           Show this help message
EOF
}

cd "$ROOT_DIR"
case "${1:-help}" in
  setup)   shift; cmd_setup "$@" ;;
  start)   shift; cmd_start "$@" ;;
  stop)    shift; cmd_stop "$@" ;;
  restart) shift; cmd_restart "$@" ;;
  status)  shift; cmd_status "$@" ;;
  log)     shift; cmd_log "$@" ;;
  bench)   shift; cmd_bench "$@" ;;
  destroy) shift; cmd_destroy "$@" ;;
  help|-h|--help) cmd_help ;;
  *) die "Unknown command: $1 (try ./run.sh help)" ;;
esac
