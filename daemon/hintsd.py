"""Warm CV/OCR daemon for mik.widget-hints listening on a Unix domain socket."""
import argparse
import collections
import json
import os
import signal
import socket
import sys
import threading
import time
import traceback

from daemon.capture import capture_active_window
from daemon.detectors import VisionEngine
from daemon import vpointer


def _px_to_win_rect(px_rect, sx, sy):
    x0, y0, x1, y1 = px_rect
    return [
        round(x0 * sx, 2),
        round(y0 * sy, 2),
        round((x1 - x0) * sx, 2),
        round((y1 - y0) * sy, 2),
    ]


class WordSession:
    def __init__(self, session_id, img, info, lines, words, send_fn):
        self.session_id = session_id
        self.img = img
        self.info = info
        self.lines = lines
        self.words = words
        self.send_fn = send_fn
        self.cache = {}  # line_id -> {"text": str, "words": {wid: str}}
        self.queued = set()
        self.queue = collections.deque()
        self.cond = threading.Condition()
        self.closed = False

    def enqueue_around(self, center_lid, radius=8):
        n = len(self.lines)
        if n == 0:
            return
        center_lid = max(0, min(n - 1, int(center_lid)))
        order = [center_lid]
        for d in range(1, radius + 1):
            if center_lid + d < n:
                order.append(center_lid + d)
            if center_lid - d >= 0:
                order.append(center_lid - d)

        with self.cond:
            if self.closed:
                return
            # Push high-priority lines to the front (in reverse so center_lid is popped first)
            added = False
            for lid in reversed(order):
                if lid not in self.cache and lid not in self.queued:
                    self.queued.add(lid)
                    self.queue.appendleft(lid)
                    added = True
            if added:
                self.cond.notify()

    def pop_batch(self, max_size=6):
        with self.cond:
            while not self.closed and not self.queue:
                self.cond.wait(timeout=1.0)
            if self.closed:
                return None
            batch = []
            while self.queue and len(batch) < max_size:
                lid = self.queue.popleft()
                self.queued.discard(lid)
                if lid not in self.cache:
                    batch.append(lid)
            return batch

    def close(self):
        with self.cond:
            self.closed = True
            self.queue.clear()
            self.queued.clear()
            self.cond.notify_all()


class HintsDaemon:
    def __init__(self, sock_path, models_dir):
        self.sock_path = sock_path
        self.models_dir = models_dir
        self.engine_lock = threading.Lock()
        t0 = time.perf_counter()
        self.engine = VisionEngine(models_dir)
        load_ms = (time.perf_counter() - t0) * 1000.0
        print(
            f"[hintsd] Ready in {load_ms:.0f}ms. Providers: {self.engine.providers_info()}",
            flush=True,
        )
        self.session_seq = 0
        self.sessions_lock = threading.Lock()
        self.sessions = {}  # session_id -> WordSession
        self.shutdown_event = threading.Event()

    def _next_session_id(self):
        with self.sessions_lock:
            self.session_seq += 1
            return self.session_seq

    def _start_ocr_worker(self, ws: WordSession):
        def worker():
            while not ws.closed and not self.shutdown_event.is_set():
                batch = ws.pop_batch(max_size=6)
                if batch is None:
                    break
                if not batch:
                    continue
                try:
                    with self.engine_lock:
                        if ws.closed:
                            break
                        res = self.engine.recognize_lines(ws.img, ws.lines, ws.words, batch)
                    if ws.closed:
                        break
                    with ws.cond:
                        ws.cache.update(res)
                    # Convert int keys to string keys for clean JSON
                    payload_lines = {
                        str(lid): {
                            "text": data["text"],
                            "words": {str(wid): txt for wid, txt in data["words"].items()},
                        }
                        for lid, data in res.items()
                    }
                    ws.send_fn(
                        {
                            "event": "ocr",
                            "session_id": ws.session_id,
                            "lines": payload_lines,
                        }
                    )
                except Exception:
                    traceback.print_exc()
                    break

        t = threading.Thread(target=worker, daemon=True)
        t.start()

    def _close_session(self, session_id):
        with self.sessions_lock:
            ws = self.sessions.pop(session_id, None)
        if ws is not None:
            ws.close()

    def _handle_client(self, conn):
        send_lock = threading.Lock()
        owned_sessions = set()

        def send_json(obj):
            data = (json.dumps(obj, separators=(",", ":")) + "\n").encode("utf-8")
            with send_lock:
                try:
                    conn.sendall(data)
                except OSError:
                    pass

        rfile = conn.makefile("r", encoding="utf-8", errors="replace")
        try:
            for raw in rfile:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    req = json.loads(raw)
                except json.JSONDecodeError:
                    send_json({"kind": "error", "message": "Invalid JSON request"})
                    continue

                cmd = req.get("cmd")
                if cmd == "ping":
                    send_json(
                        {
                            "ok": True,
                            "providers": self.engine.providers_info(),
                        }
                    )
                elif cmd == "elements":
                    self._cmd_elements(send_json)
                elif cmd == "words":
                    sid = self._cmd_words(send_json)
                    if sid is not None:
                        owned_sessions.add(sid)
                elif cmd == "prioritize":
                    sid = req.get("session_id")
                    lid = req.get("line_id")
                    radius = int(req.get("radius", 8))
                    with self.sessions_lock:
                        ws = self.sessions.get(sid)
                    if ws is not None and lid is not None:
                        ws.enqueue_around(lid, radius=radius)
                elif cmd == "recognize":
                    self._cmd_recognize(req, send_json)
                elif cmd == "click":
                    self._cmd_click(req, send_json)
                elif cmd == "close_session":
                    sid = req.get("session_id")
                    if sid is not None:
                        owned_sessions.discard(sid)
                        self._close_session(sid)
                elif cmd == "quit":
                    break
                else:
                    send_json({"kind": "error", "message": f"Unknown command: {cmd}"})
        except Exception:
            traceback.print_exc()
        finally:
            for sid in list(owned_sessions):
                self._close_session(sid)
            try:
                rfile.close()
            except Exception:
                pass
            try:
                conn.close()
            except Exception:
                pass

    def _cmd_elements(self, send_json):
        try:
            t_start = time.perf_counter()
            img, info, cap_ms = capture_active_window()
            with self.engine_lock:
                boxes, det_timing = self.engine.detect_elements(img)
            sx, sy = info["scale_x"], info["scale_y"]
            wx, wy = info["window"]["x"], info["window"]["y"]
            items = []
            for idx, b in enumerate(boxes):
                rect = _px_to_win_rect(b, sx, sy)
                items.append(
                    {
                        "id": idx,
                        "rect": rect,
                        "cx": round(wx + rect[0] + rect[2] * 0.5, 2),
                        "cy": round(wy + rect[1] + rect[3] * 0.5, 2),
                    }
                )
            total_ms = round((time.perf_counter() - t_start) * 1000.0, 1)
            send_json(
                {
                    "kind": "elements",
                    "session_id": self._next_session_id(),
                    "window": info["window"],
                    "monitor": info["monitor"],
                    "items": items,
                    "timing_ms": {
                        "capture_ms": round(cap_ms, 1),
                        **det_timing,
                        "total_ms": total_ms,
                    },
                }
            )
        except Exception as e:
            send_json({"kind": "error", "message": str(e)})

    def _cmd_words(self, send_json):
        try:
            t_start = time.perf_counter()
            img, info, cap_ms = capture_active_window()
            with self.engine_lock:
                lines, words, det_timing = self.engine.detect_words(img)
            sx, sy = info["scale_x"], info["scale_y"]
            sid = self._next_session_id()

            ws = WordSession(sid, img, info, lines, words, send_json)
            with self.sessions_lock:
                # Keep memory bounded: close any stale sessions beyond the last 2
                if len(self.sessions) >= 2:
                    oldest = sorted(self.sessions.keys())[:-1]
                    for old_id in oldest:
                        old_ws = self.sessions.pop(old_id, None)
                        if old_ws:
                            old_ws.close()
                self.sessions[sid] = ws
            self._start_ocr_worker(ws)

            out_lines = [
                {
                    "id": ln["id"],
                    "rect": _px_to_win_rect(ln["px_rect"], sx, sy),
                    "word_ids": ln["word_ids"],
                }
                for ln in lines
            ]
            out_words = [
                {
                    "id": w["id"],
                    "line_id": w["line_id"],
                    "rect": _px_to_win_rect(w["px_rect"], sx, sy),
                }
                for w in words
            ]
            total_ms = round((time.perf_counter() - t_start) * 1000.0, 1)
            send_json(
                {
                    "kind": "words",
                    "session_id": sid,
                    "window": info["window"],
                    "monitor": info["monitor"],
                    "lines": out_lines,
                    "items": out_words,
                    "timing_ms": {
                        "capture_ms": round(cap_ms, 1),
                        **det_timing,
                        "total_ms": total_ms,
                    },
                }
            )
            return sid
        except Exception as e:
            send_json({"kind": "error", "message": str(e)})
            return None

    def _cmd_recognize(self, req, send_json):
        sid = req.get("session_id")
        req_id = req.get("req_id", 0)
        line_ids = [int(x) for x in req.get("line_ids", [])]
        with self.sessions_lock:
            ws = self.sessions.get(sid)
        if ws is None:
            send_json({"event": "ocr_sync", "session_id": sid, "req_id": req_id, "lines": {}})
            return

        with ws.cond:
            missing = [lid for lid in line_ids if lid not in ws.cache]
        if missing:
            with self.engine_lock:
                res = self.engine.recognize_lines(ws.img, ws.lines, ws.words, missing)
            with ws.cond:
                ws.cache.update(res)

        payload_lines = {}
        with ws.cond:
            for lid in line_ids:
                data = ws.cache.get(lid)
                if data is not None:
                    payload_lines[str(lid)] = {
                        "text": data["text"],
                        "words": {str(wid): txt for wid, txt in data["words"].items()},
                    }
        send_json(
            {
                "event": "ocr_sync",
                "session_id": sid,
                "req_id": req_id,
                "lines": payload_lines,
            }
        )

    def _cmd_click(self, req, send_json):
        try:
            x = float(req["x"])
            y = float(req["y"])
            hover_only = bool(req.get("hover_only", False))
            vpointer.click(x, y, hover_only=hover_only)
            send_json({"done": "hover" if hover_only else "click", "ok": True})
        except Exception as e:
            send_json({"done": "click", "ok": False, "message": str(e)})

    def serve(self):
        if os.path.exists(self.sock_path):
            os.unlink(self.sock_path)
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(self.sock_path)
        os.chmod(self.sock_path, 0o600)
        srv.listen(8)
        srv.settimeout(0.5)

        def _stop_handler(_sig, _frame):
            self.shutdown_event.set()

        signal.signal(signal.SIGTERM, _stop_handler)
        signal.signal(signal.SIGINT, _stop_handler)

        try:
            while not self.shutdown_event.is_set():
                try:
                    conn, _ = srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                t = threading.Thread(target=self._handle_client, args=(conn,), daemon=True)
                t.start()
        finally:
            with self.sessions_lock:
                for ws in self.sessions.values():
                    ws.close()
                self.sessions.clear()
            srv.close()
            if os.path.exists(self.sock_path):
                try:
                    os.unlink(self.sock_path)
                except OSError:
                    pass


def main():
    parser = argparse.ArgumentParser(description="mik.widget-hints CV/OCR daemon")
    parser.add_argument(
        "--socket",
        default=os.path.join(os.environ.get("XDG_RUNTIME_DIR", "/tmp"), "mik-widget-hints.sock"),
    )
    parser.add_argument(
        "--models-dir",
        default=os.path.join(
            os.environ.get("MIK_HINTS_HOME")
            or os.path.join(os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share"), "mik.widget-hints"),
            "models",
        ),
    )
    args = parser.parse_args()
    daemon = HintsDaemon(args.socket, args.models_dir)
    daemon.serve()


if __name__ == "__main__":
    main()
