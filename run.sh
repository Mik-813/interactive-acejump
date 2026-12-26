#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# State lives outside the plugin folder: the omarchy shell watches plugin folders
# recursively and reloads every plugin whenever a file inside one changes.
RUNTIME_DIR="${MIK_HINTS_HOME:-${XDG_DATA_HOME:-$HOME/.local/share}/mik.widget-hints}"
UV_BIN="$RUNTIME_DIR/bin/uv"
VENV_DIR="$RUNTIME_DIR/venv"
PYTHON_BIN="$VENV_DIR/bin/python"
MODELS_DIR="$RUNTIME_DIR/models"
LOG_FILE="$RUNTIME_DIR/hintsd.log"
PID_FILE="${XDG_RUNTIME_DIR:-/tmp}/mik-widget-hints.pid"
SOCK_PATH="${XDG_RUNTIME_DIR:-/tmp}/mik-widget-hints.sock"
CONTROL_LOCK="${XDG_RUNTIME_DIR:-/tmp}/mik-widget-hints.lock"
SERVICE_NAME="mik-widget-hints.service"
SERVICE_FILE="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/$SERVICE_NAME"

PYTHON_VERSION="3.12.16"
LOCK_FILE="$ROOT_DIR/requirements.lock"

UV_VERSION="0.14.0"
UV_SHA256="5ef099434875a9c9178db4c6d058b829f9b0619aaf9258ee38dec848acc216b9"
UV_MAX_BYTES=33554432 # 32 MiB; the archive is 17 MB

# ONNX export of icon_detect from microsoft/OmniParser-v2.0, pinned to a revision.
ICON_DETECT_URL="https://huggingface.co/iaa2005/OmniParser-v2-icon-detect-ONNX/resolve/b2c82d53d9f464e916ac203a6803ae30452413ac/model.onnx"
ICON_DETECT_SHA256="f0d35b8d80f1c22eafb2977e835e297eeea7f3ee9ec603e75d495051a0b00f5a"
ICON_DETECT_MAX_BYTES=100663296 # 96 MiB; the model is 81 MB
ICON_DETECT_PATH="$MODELS_DIR/icon_detect_v2.onnx"

# Seconds one download may take. Raise it on a very slow connection.
DOWNLOAD_DEADLINE="${MIK_HINTS_DOWNLOAD_DEADLINE:-900}"
# Seconds each install step (Python, packages, OCR models) may take.
SETUP_DEADLINE="${MIK_HINTS_SETUP_DEADLINE:-3600}"
PACKAGE_FILE_MAX_BYTES=1073741824  # 1 GiB; the largest installed file is 491 MB
OCR_MODEL_FILE_MAX_BYTES=268435456 # 256 MiB

export UV_CACHE_DIR="$RUNTIME_DIR/cache"
export UV_PYTHON_INSTALL_DIR="$RUNTIME_DIR/python"
export UV_PYTHON_PREFERENCE="only-managed"
export XDG_CACHE_HOME="$RUNTIME_DIR/xdg-cache"
export HF_HOME="$RUNTIME_DIR/hf"

info() { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33mWARN:\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[1;31mERR:\033[0m %s\n' "$*" >&2; exit 1; }

service_installed() {
  [ -f "$SERVICE_FILE" ]
}

# A recycled PID can belong to any process, so match hintsd's own arguments too.
is_daemon() {
  local args
  [[ "$1" =~ ^[0-9]+$ ]] || return 1
  args="$(tr '\0' '\n' 2>/dev/null <"/proc/$1/cmdline")" || return 1
  grep -qxF -- "daemon.hintsd" <<<"$args" && grep -qxF -- "$SOCK_PATH" <<<"$args"
}

# Run start and stop one at a time; concurrent starts would each launch a daemon.
with_control_lock() {
  (
    flock -w 60 9 || die "Another run.sh start or stop is still in progress"
    "$@"
  ) 9>"$CONTROL_LOCK"
}

is_running() {
  if service_installed; then
    systemctl --user is-active --quiet "$SERVICE_NAME"
    return
  fi
  [ -f "$PID_FILE" ] || return 1
  local pid
  pid="$(cat "$PID_FILE" 2>/dev/null || true)"
  is_daemon "$pid"
}

# run_limited WHAT MAX_FILE_BYTES CMD...: bound the run time and the size of each file written.
run_limited() {
  local what="$1" max_kib="$(($2 / 1024))" status=0
  shift 2
  (
    # Fails only when a stricter hard limit is already in place.
    ulimit -f "$max_kib" 2>/dev/null || true
    # --foreground keeps Ctrl+C working.
    exec timeout --foreground --kill-after=10 "$SETUP_DEADLINE" "$@"
  ) || status=$?
  case "$status" in
    0) ;;
    124|137) die "$what did not finish within $SETUP_DEADLINE seconds" ;;
    *) die "$what failed (status $status)" ;;
  esac
}

# download URL SHA256 MAX_BYTES DEST: DEST appears only once the checksum matches.
download() {
  local url="$1" sha256="$2" max_bytes="$3" dest="$4"
  local tmp="$dest.tmp"
  # --max-filesize also aborts mid-transfer when the server announces no size.
  if ! curl -fsSL --connect-timeout 15 --max-time "$DOWNLOAD_DEADLINE" \
    --speed-limit 1024 --speed-time 30 --max-filesize "$max_bytes" -o "$tmp" "$url"; then
    rm -f "$tmp"
    die "Download failed, timed out or exceeded $max_bytes bytes: $url"
  fi
  if ! printf '%s  %s\n' "$sha256" "$tmp" | sha256sum -c --quiet -; then
    rm -f "$tmp"
    die "Checksum mismatch; refusing to install $url"
  fi
  mv "$tmp" "$dest"
}

ensure_uv() {
  if [ -x "$UV_BIN" ]; then
    return 0
  fi
  info "Downloading standalone uv $UV_VERSION into $RUNTIME_DIR/bin..."
  mkdir -p "$RUNTIME_DIR/bin"
  local archive="$RUNTIME_DIR/bin/uv.tar.gz"
  download "https://github.com/astral-sh/uv/releases/download/$UV_VERSION/uv-x86_64-unknown-linux-gnu.tar.gz" \
    "$UV_SHA256" "$UV_MAX_BYTES" "$archive"
  tar -xzf "$archive" -C "$RUNTIME_DIR/bin" --strip-components=1
  rm -f "$archive"
}

migrate_legacy() {
  # Older versions kept models/, .runtime/ and .venv/ inside the plugin folder.
  # The old models/ holds a superseded icon_detect, so it is not moved.
  local d
  for d in bin cache python; do
    if [ -d "$ROOT_DIR/.runtime/$d" ] && [ ! -e "$RUNTIME_DIR/$d" ]; then
      info "Moving .runtime/$d out of the plugin folder..."
      mv "$ROOT_DIR/.runtime/$d" "$RUNTIME_DIR/$d"
    fi
  done
  for d in .venv .runtime models; do
    if [ -e "$ROOT_DIR/$d" ]; then
      warn "$ROOT_DIR/$d is no longer used; remove it with: rm -rf '$ROOT_DIR/$d'"
    fi
  done
}

cmd_setup() {
  mkdir -p "$RUNTIME_DIR" "$MODELS_DIR"
  migrate_legacy
  ensure_uv

  if [ -x "$PYTHON_BIN" ] && [ "$("$PYTHON_BIN" -c 'import platform; print(platform.python_version())')" != "$PYTHON_VERSION" ]; then
    info "Recreating the Python environment on Python $PYTHON_VERSION..."
    rm -rf "$VENV_DIR"
  fi
  if [ ! -x "$PYTHON_BIN" ]; then
    info "Creating isolated Python $PYTHON_VERSION environment in $VENV_DIR..."
    run_limited "Creating the Python environment" "$PACKAGE_FILE_MAX_BYTES" \
      "$UV_BIN" venv -q --python "$PYTHON_VERSION" "$VENV_DIR"
  fi

  # requirements.lock pins every package, transitive ones included, to one
  # version and its sha256 hashes. sync installs exactly that set, removes
  # anything else, and refuses any file whose hash does not match.
  info "Installing locked CV & OCR dependencies (CUDA 12 + cuDNN 9.5 for Pascal+ GPUs, CPU fallback)..."
  run_limited "Installing dependencies" "$PACKAGE_FILE_MAX_BYTES" \
    "$UV_BIN" pip sync -q --python "$PYTHON_BIN" --require-hashes "$LOCK_FILE"

  if [ ! -f "$ICON_DETECT_PATH" ]; then
    info "Downloading OmniParser v2 icon_detect ONNX model..."
    download "$ICON_DETECT_URL" "$ICON_DETECT_SHA256" "$ICON_DETECT_MAX_BYTES" "$ICON_DETECT_PATH"
  fi
  rm -f "$MODELS_DIR/icon_detect.onnx" # superseded by icon_detect_v2.onnx

  info "Pre-fetching RapidOCR PP-OCRv5 mobile det & rec models..."
  run_limited "Fetching the RapidOCR models" "$OCR_MODEL_FILE_MAX_BYTES" "$PYTHON_BIN" -c "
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
  with_control_lock start_daemon
}

start_daemon() {
  if [ ! -x "$PYTHON_BIN" ] || [ ! -f "$ICON_DETECT_PATH" ]; then
    die "Environment not set up yet. Run: ./run.sh setup"
  fi
  if is_running; then
    info "hintsd already running (socket $SOCK_PATH)"
    return 0
  fi
  if service_installed; then
    info "Starting $SERVICE_NAME..."
    systemctl --user start "$SERVICE_NAME"
    for _ in $(seq 1 100); do
      if [ -S "$SOCK_PATH" ]; then
        info "hintsd ready (socket $SOCK_PATH)"
        return 0
      fi
      systemctl --user is-active --quiet "$SERVICE_NAME" || die "hintsd exited during startup (see ./run.sh log)"
      sleep 0.2
    done
    warn "hintsd started but socket not ready yet; check ./run.sh log"
    return 0
  fi
  mkdir -p "$RUNTIME_DIR"
  rm -f "$SOCK_PATH"
  info "Starting hintsd daemon..."
  PYTHONDONTWRITEBYTECODE=1 nohup "$PYTHON_BIN" -u -m daemon.hintsd --socket "$SOCK_PATH" --models-dir "$MODELS_DIR" \
    >>"$LOG_FILE" 2>&1 </dev/null 9>&- &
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
  with_control_lock stop_daemon
}

stop_daemon() {
  if service_installed; then
    info "Stopping $SERVICE_NAME..."
    systemctl --user stop "$SERVICE_NAME" || true
  elif is_running; then
    local pid
    pid="$(cat "$PID_FILE")"
    info "Stopping hintsd (pid $pid)..."
    kill "$pid" 2>/dev/null || true
    for _ in $(seq 1 30); do
      is_daemon "$pid" || break
      sleep 0.1
    done
    if is_daemon "$pid"; then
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
    if service_installed; then
      printf 'hintsd: running via %s (pid %s, socket %s)\n' "$SERVICE_NAME" \
        "$(systemctl --user show -p MainPID --value "$SERVICE_NAME")" "$SOCK_PATH"
    else
      printf 'hintsd: running (pid %s, socket %s)\n' "$(cat "$PID_FILE")" "$SOCK_PATH"
    fi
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

cmd_service_install() {
  if [ ! -x "$PYTHON_BIN" ] || [ ! -f "$ICON_DETECT_PATH" ]; then
    die "Environment not set up yet. Run: ./run.sh setup"
  fi
  if ! service_installed && is_running; then
    cmd_stop
  fi
  mkdir -p "$(dirname "$SERVICE_FILE")" "$RUNTIME_DIR"
  info "Writing $SERVICE_FILE..."
  cat >"$SERVICE_FILE" <<EOF
[Unit]
Description=mik.widget-hints CV/OCR daemon
PartOf=graphical-session.target
After=graphical-session.target

[Service]
Type=simple
WorkingDirectory=$ROOT_DIR
Environment=XDG_CACHE_HOME=$XDG_CACHE_HOME
Environment=HF_HOME=$HF_HOME
Environment=PYTHONDONTWRITEBYTECODE=1
ExecStart=$PYTHON_BIN -u -m daemon.hintsd --socket %t/mik-widget-hints.sock --models-dir $MODELS_DIR
StandardOutput=append:$LOG_FILE
StandardError=append:$LOG_FILE
Restart=on-failure
RestartSec=3

[Install]
WantedBy=graphical-session.target
EOF
  systemctl --user daemon-reload
  systemctl --user enable "$SERVICE_NAME"
  systemctl --user restart "$SERVICE_NAME"
  info "hintsd now starts with your session and stays warm."
}

cmd_service_uninstall() {
  if ! service_installed; then
    info "$SERVICE_NAME is not installed."
    return 0
  fi
  systemctl --user disable --now "$SERVICE_NAME" || true
  rm -f "$SERVICE_FILE" "$SOCK_PATH"
  systemctl --user daemon-reload
  info "Removed $SERVICE_NAME."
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
    printf "This will stop hintsd and permanently remove %s.\n" "$RUNTIME_DIR"
    printf "Type 'destroy' to continue: "
    local confirm=""
    read -r confirm
    if [ "$confirm" != "destroy" ]; then
      info "Aborted."
      exit 1
    fi
  fi
  cmd_stop
  cmd_service_uninstall
  info "Removing $RUNTIME_DIR..."
  rm -rf "$RUNTIME_DIR"
  info "Clean! Nothing left behind."
}

cmd_help() {
  cat <<'EOF'
mik.widget-hints — Vision-based desktop hints runner

Usage: ./run.sh <command> [args]

Commands:
  setup          Create isolated Python env and download CV/OCR models
  start          Start the warm hintsd daemon (GPU CUDA with CPU fallback)
  stop           Stop the hintsd daemon
  restart        Restart the hintsd daemon
  status         Show daemon status and loaded providers
  log [N|-f]     Show last N lines (default 50) or follow (-f) daemon log
  bench [img]    Benchmark capture, element detection, text det & lazy OCR
  service-install    Run hintsd as a systemd user service (stays warm across logins)
  service-uninstall  Remove the systemd user service
  destroy [-y]   Stop daemon, remove the service, and wipe all state
  help           Show this help message

State (venv, models, logs) lives in $MIK_HINTS_HOME, default
~/.local/share/mik.widget-hints, outside the plugin folder.
Each setup download may take 900 seconds; set MIK_HINTS_DOWNLOAD_DEADLINE to change that.
Each install step may take 3600 seconds; set MIK_HINTS_SETUP_DEADLINE to change that.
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
  service-install)   shift; cmd_service_install "$@" ;;
  service-uninstall) shift; cmd_service_uninstall "$@" ;;
  destroy) shift; cmd_destroy "$@" ;;
  help|-h|--help) cmd_help ;;
  *) die "Unknown command: $1 (try ./run.sh help)" ;;
esac
