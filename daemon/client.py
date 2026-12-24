"""Zero-dependency stdlib client bridge between Hints.qml and hintsd."""
import json
import os
import socket
import subprocess
import sys
import threading
import time

SOCK_PATH = os.environ.get(
    "MIK_HINTS_SOCK",
    os.path.join(os.environ.get("XDG_RUNTIME_DIR", "/tmp"), "mik-widget-hints.sock"),
)
ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def connect_or_start(sock_path=SOCK_PATH):
    def _try():
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.connect(sock_path)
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
        subprocess.run(
            [run_sh, "start"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        for _ in range(50):
            try:
                return _try()
            except OSError:
                time.sleep(0.1)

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

    # Kick off the initial detection immediately
    initial = json.dumps({"cmd": mode}) + "\n"
    sock.sendall(initial.encode("utf-8"))

    stop_evt = threading.Event()

    def sock_to_stdout():
        rfile = sock.makefile("r", encoding="utf-8", errors="replace")
        try:
            for line in rfile:
                sys.stdout.write(line)
                sys.stdout.flush()
        except Exception:
            pass
        finally:
            stop_evt.set()

    t = threading.Thread(target=sock_to_stdout, daemon=True)
    t.start()

    try:
        for line in sys.stdin:
            if stop_evt.is_set():
                break
            stripped = line.strip()
            if not stripped:
                continue
            if stripped == "quit":
                try:
                    sock.sendall(b'{"cmd":"quit"}\n')
                except OSError:
                    pass
                break
            try:
                sock.sendall((stripped + "\n").encode("utf-8"))
            except OSError:
                break
            if '"quit"' in stripped:
                break
    except KeyboardInterrupt:
        pass
    finally:
        try:
            sock.close()
        except Exception:
            pass
    return 0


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
