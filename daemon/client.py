"""Zero-dependency stdlib client bridge between Hints.qml and hintsd."""
import json
import os
import select
import socket
import subprocess
import sys
import time

SOCK_PATH = os.environ.get(
    "MIK_HINTS_SOCK",
    os.path.join(os.environ.get("XDG_RUNTIME_DIR", "/tmp"), "mik-widget-hints.sock"),
)
# Longest wait for a stuck daemon to take a request.
IO_TIMEOUT_S = 5.0
# run.sh waits up to 20 s for the socket while the models load.
START_TIMEOUT_S = 30.0
# How long to keep trying to connect once run.sh start has returned.
RETRY_S = 5.0
ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def connect_or_start(sock_path=SOCK_PATH):
    def _try(timeout=IO_TIMEOUT_S):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(timeout)
        try:
            s.connect(sock_path)
        except OSError:
            s.close()
            raise
        return s

    try:
        return _try()
    except OSError:
        pass

    # Do not auto-start the default production daemon when an explicit custom socket is configured.
    if os.environ.get("MIK_HINTS_SOCK"):
        raise RuntimeError(f"hintsd is not listening on {sock_path}")

    run_sh = os.path.join(ROOT_DIR, "run.sh")
    if os.path.isfile(run_sh):
        # Tells the overlay to wait longer than for a normal scan.
        print(json.dumps({"event": "starting"}), flush=True)
        try:
            subprocess.run(
                [run_sh, "start"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=START_TIMEOUT_S,
            )
        except subprocess.TimeoutExpired:
            pass
        deadline = time.monotonic() + RETRY_S
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                return _try(min(IO_TIMEOUT_S, remaining))
            except OSError:
                time.sleep(min(0.1, max(0, deadline - time.monotonic())))

    raise RuntimeError("hintsd is not running. Run ./run.sh setup && ./run.sh start")


def cmd_ping():
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(3.0)
        s.connect(SOCK_PATH)
        s.sendall(b'{"cmd":"ping"}\n')
        data = s.recv(65536).decode("utf-8", errors="replace").strip()
        s.close()
        print(data)
        return 0
    except Exception as e:
        print(json.dumps({"ok": False, "error": str(e)}))
        return 1


def cmd_session(mode):
    try:
        sock = connect_or_start()
    except Exception as e:
        print(json.dumps({"kind": "error", "message": str(e)}), flush=True)
        return 1

    try:
        # Kick off the initial detection immediately
        sock.sendall((json.dumps({"cmd": mode}) + "\n").encode("utf-8"))
        return _relay(sock)
    except KeyboardInterrupt:
        return 0
    except OSError:
        return 1
    finally:
        sock.close()


def _relay(sock):
    """Copy between the overlay and the daemon until either side is done."""
    stdin_fd = sys.stdin.fileno()
    pending = b""
    while True:
        ready, _, _ = select.select([sock, stdin_fd], [], [])
        if sock in ready:
            data = sock.recv(65536)
            if not data:
                return 1
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()
        if stdin_fd in ready:
            data = os.read(stdin_fd, 65536)
            if not data:
                return 0
            *lines, pending = (pending + data).split(b"\n")
            for line in lines:
                line = line.strip()
                if line == b"quit":
                    sock.sendall(b'{"cmd":"quit"}\n')
                    return 0
                if line:
                    sock.sendall(line + b"\n")


def main():
    if len(sys.argv) < 2:
        sys.stderr.write("Usage: python3 -m daemon.client <ping|session> [elements|words]\n")
        return 2
    sub = sys.argv[1]
    if sub == "ping":
        return cmd_ping()
    if sub == "session":
        mode = sys.argv[2] if len(sys.argv) > 2 else "words"
        if mode not in ("elements", "words"):
            mode = "words"
        return cmd_session(mode)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
