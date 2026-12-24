"""Warm CV/OCR daemon for mik.widget-hints listening on a Unix domain socket."""
import argparse
import collections
import json
import os
import signal
import socket
import threading
import time
import traceback

from daemon.capture import box_to_monitor_coords, list_monitors, start_parallel_captures
from daemon.detectors import VisionEngine
from daemon.labels import make_monitor_labels
from daemon import vpointer


def _px_to_mon_rect(px_rect, sx, sy):
    x0, y0, x1, y1 = px_rect
    return [
        round(x0 * sx, 2),
        round(y0 * sy, 2),
        round((x1 - x0) * sx, 2),
        round((y1 - y0) * sy, 2),
    ]


class WordSession:
    """Holds per-monitor images, word/line layouts, and lazy OCR queues for one summon."""

    def __init__(self, session_id, send_fn):
        self.session_id = session_id
        self.send_fn = send_fn
        self.monitors = {}  # mon_name -> {"img", "info", "lines", "words", "cache"}
        self.default_monitor = None
        self.queued = set()  # (mon_name, line_id)
        self.queue = collections.deque()  # (mon_name, line_id)
        self.cond = threading.Condition()
        self.closed = False

    def add_monitor(self, mon_name, img, info, lines, words):
        with self.cond:
            if self.closed:
                return
            if self.default_monitor is None:
                self.default_monitor = mon_name
            self.monitors[mon_name] = {
                "img": img,
                "info": info,
                "lines": lines,
                "words": words,
                "cache": {},
            }

    def resolve_monitor(self, mon_name):
        if mon_name and mon_name in self.monitors:
            return mon_name
        return self.default_monitor

    def enqueue_around(self, center_lid, radius=8, mon_name=None):
        with self.cond:
            if self.closed:
                return
            target = self.resolve_monitor(mon_name)
            mdata = self.monitors.get(target)
            if mdata is None:
                return
            n = len(mdata["lines"])
            if n == 0:
                return
            center_lid = max(0, min(n - 1, int(center_lid)))
            order = [center_lid]
            for d in range(1, radius + 1):
                if center_lid + d < n:
                    order.append(center_lid + d)
                if center_lid - d >= 0:
                    order.append(center_lid - d)

            added = False
            cache = mdata["cache"]
            for lid in reversed(order):
                key = (target, lid)
                if lid not in cache and key not in self.queued:
                    self.queued.add(key)
                    self.queue.appendleft(key)
                    added = True
            if added:
                self.cond.notify()

    def pop_batch(self, max_size=6):
        """Return (mon_name, [line_id, ...]) for a single monitor, or None when closed."""
        with self.cond:
            while not self.closed and not self.queue:
                self.cond.wait(timeout=1.0)
            if self.closed:
                return None
            first_mon = None
            batch = []
            requeue = []
            while self.queue and len(batch) < max_size:
                mon_name, lid = self.queue.popleft()
                if first_mon is None:
                    first_mon = mon_name
                if mon_name != first_mon:
                    requeue.append((mon_name, lid))
                    continue
                self.queued.discard((mon_name, lid))
                mdata = self.monitors.get(mon_name)
                if mdata is not None and lid not in mdata["cache"]:
                    batch.append(lid)
            for item in reversed(requeue):
                self.queue.appendleft(item)
            return first_mon, batch

    def close(self):
        with self.cond:
            self.closed = True
            self.queue.clear()
            self.queued.clear()
            self.cond.notify_all()


class HintsDaemon:
    def __init__(self, sock_path, models_dir, engine=None):
        self.sock_path = sock_path
        self.models_dir = models_dir
        self.engine_lock = threading.Lock()
        if engine is not None:
            self.engine = engine
        else:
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
                popped = ws.pop_batch(max_size=6)
                if popped is None:
                    break
                mon_name, batch = popped
                if not batch or not mon_name:
                    continue
                with ws.cond:
                    mdata = ws.monitors.get(mon_name)
                    if mdata is None or ws.closed:
                        continue
                    img, lines, words = mdata["img"], mdata["lines"], mdata["words"]
                try:
                    with self.engine_lock:
                        if ws.closed:
                            break
                        res = self.engine.recognize_lines(img, lines, words, batch)
                    if ws.closed:
                        break
                    with ws.cond:
                        mdata = ws.monitors.get(mon_name)
                        if mdata is not None:
                            mdata["cache"].update(res)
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
                            "monitor": mon_name,
                            "lines": payload_lines,
                        }
                    )
                except Exception:
                    traceback.print_exc()
                    break

        t = threading.Thread(target=worker, daemon=True)
        t.start()

    def _register_word_session(self, ws):
        with self.sessions_lock:
            if len(self.sessions) >= 2:
                oldest = sorted(self.sessions.keys())[:-1]
                for old_id in oldest:
                    old_ws = self.sessions.pop(old_id, None)
                    if old_ws:
                        old_ws.close()
            self.sessions[ws.session_id] = ws

    def _close_session(self, session_id):
        with self.sessions_lock:
            ws = self.sessions.pop(session_id, None)
        if ws is not None:
            ws.close()

    def _handle_client(self, conn):
        send_lock = threading.Lock()
        owned_sessions = set()
        scan_lock = threading.Lock()
        active_scan_cancel = [None]  # mutable single-slot holder for current scan Event

        def cancel_active_scan():
            with scan_lock:
                evt = active_scan_cancel[0]
                if evt is not None:
                    evt.set()
                    active_scan_cancel[0] = None

        def start_scan(target, *args):
            cancel_active_scan()
            cancel_evt = threading.Event()
            with scan_lock:
                active_scan_cancel[0] = cancel_evt
            t = threading.Thread(target=target, args=(*args, cancel_evt), daemon=True)
            t.start()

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
                    sid = self._next_session_id()
                    start_scan(self._scan_elements, sid, send_json)
                elif cmd == "words":
                    sid = self._next_session_id()
                    ws = WordSession(sid, send_json)
                    self._register_word_session(ws)
                    owned_sessions.add(sid)
                    self._start_ocr_worker(ws)
                    start_scan(self._scan_words, ws, send_json)
                elif cmd == "prioritize":
                    # User picked a word; cancel unstarted secondary monitor scans to free GPU
                    cancel_active_scan()
                    sid = req.get("session_id")
                    lid = req.get("line_id")
                    mon_name = req.get("monitor")
                    radius = int(req.get("radius", 8))
                    with self.sessions_lock:
                        ws = self.sessions.get(sid)
                    if ws is not None and lid is not None:
                        ws.enqueue_around(lid, radius=radius, mon_name=mon_name)
                elif cmd == "recognize":
                    cancel_active_scan()
                    self._cmd_recognize(req, send_json)
                elif cmd == "click":
                    cancel_active_scan()
                    self._cmd_click(req, send_json)
                elif cmd == "close_session":
                    cancel_active_scan()
                    sid = req.get("session_id")
                    if sid is not None:
                        owned_sessions.discard(sid)
                        self._close_session(sid)
                elif cmd == "quit":
                    cancel_active_scan()
                    break
                else:
                    send_json({"kind": "error", "message": f"Unknown command: {cmd}"})
        except Exception:
            traceback.print_exc()
        finally:
            cancel_active_scan()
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

    def _scan_elements(self, sid, send_json, cancel_evt):
        pool = None
        try:
            monitors = list_monitors()
            mon_count = len(monitors)
            pool, futures = start_parallel_captures(monitors)
            emitted = 0

            for idx, (mon, fut) in enumerate(futures):
                if cancel_evt.is_set() or self.shutdown_event.is_set():
                    break
                t_mon = time.perf_counter()
                try:
                    img, info, cap_ms = fut.result()
                except Exception as e:
                    if idx == 0 and mon_count == 1:
                        raise
                    print(f"[hintsd] Capture failed on {mon['name']}: {e}", flush=True)
                    continue
                if cancel_evt.is_set() or self.shutdown_event.is_set():
                    break

                with self.engine_lock:
                    if cancel_evt.is_set() or self.shutdown_event.is_set():
                        break
                    boxes, det_timing = self.engine.detect_elements(img)

                if cancel_evt.is_set() or self.shutdown_event.is_set():
                    break

                labels = make_monitor_labels(len(boxes), idx, mon_count)
                items = []
                for item_idx, (b, lbl) in enumerate(zip(boxes, labels)):
                    coords = box_to_monitor_coords(b, info)
                    items.append(
                        {
                            "id": item_idx,
                            "label": lbl,
                            "rect": [coords["x"], coords["y"], coords["w"], coords["h"]],
                            "cx": coords["cx"],
                            "cy": coords["cy"],
                        }
                    )

                total_ms = round((time.perf_counter() - t_mon) * 1000.0, 1)
                emitted += 1
                send_json(
                    {
                        "kind": "elements",
                        "session_id": sid,
                        "monitor": info["monitor"],
                        "monitor_index": idx,
                        "monitor_count": mon_count,
                        "done": idx == mon_count - 1,
                        "items": items,
                        "timing_ms": {
                            "capture_ms": round(cap_ms, 1),
                            **det_timing,
                            "total_ms": total_ms,
                        },
                    }
                )

            if emitted == 0 and not cancel_evt.is_set() and not self.shutdown_event.is_set():
                send_json({"kind": "error", "message": "Failed to capture any monitor"})
        except Exception as e:
            if not cancel_evt.is_set():
                send_json({"kind": "error", "message": str(e)})
        finally:
            if pool is not None:
                pool.shutdown(wait=False, cancel_futures=True)

    def _scan_words(self, ws, send_json, cancel_evt):
        pool = None
        try:
            monitors = list_monitors()
            mon_count = len(monitors)
            pool, futures = start_parallel_captures(monitors)
            emitted = 0

            for idx, (mon, fut) in enumerate(futures):
                if cancel_evt.is_set() or ws.closed or self.shutdown_event.is_set():
                    break
                t_mon = time.perf_counter()
                try:
                    img, info, cap_ms = fut.result()
                except Exception as e:
                    if idx == 0 and mon_count == 1:
                        raise
                    print(f"[hintsd] Capture failed on {mon['name']}: {e}", flush=True)
                    continue
                if cancel_evt.is_set() or ws.closed or self.shutdown_event.is_set():
                    break

                with self.engine_lock:
                    if cancel_evt.is_set() or ws.closed or self.shutdown_event.is_set():
                        break
                    lines, words, det_timing = self.engine.detect_words(img)

                if cancel_evt.is_set() or ws.closed or self.shutdown_event.is_set():
                    break

                mon_name = info["monitor"]["name"]
                ws.add_monitor(mon_name, img, info, lines, words)

                sx, sy = info["scale_x"], info["scale_y"]
                labels = make_monitor_labels(len(words), idx, mon_count)
                out_lines = [
                    {
                        "id": ln["id"],
                        "rect": _px_to_mon_rect(ln["px_rect"], sx, sy),
                        "word_ids": ln["word_ids"],
                    }
                    for ln in lines
                ]
                out_words = [
                    {
                        "id": w["id"],
                        "line_id": w["line_id"],
                        "label": lbl,
                        "rect": _px_to_mon_rect(w["px_rect"], sx, sy),
                    }
                    for w, lbl in zip(words, labels)
                ]
                total_ms = round((time.perf_counter() - t_mon) * 1000.0, 1)
                emitted += 1
                send_json(
                    {
                        "kind": "words",
                        "session_id": ws.session_id,
                        "monitor": info["monitor"],
                        "monitor_index": idx,
                        "monitor_count": mon_count,
                        "done": idx == mon_count - 1,
                        "lines": out_lines,
                        "items": out_words,
                        "timing_ms": {
                            "capture_ms": round(cap_ms, 1),
                            **det_timing,
                            "total_ms": total_ms,
                        },
                    }
                )

            if emitted == 0 and not cancel_evt.is_set() and not ws.closed and not self.shutdown_event.is_set():
                send_json({"kind": "error", "message": "Failed to capture any monitor"})
        except Exception as e:
            if not cancel_evt.is_set() and not ws.closed:
                send_json({"kind": "error", "message": str(e)})
        finally:
            if pool is not None:
                pool.shutdown(wait=False, cancel_futures=True)

    def _cmd_recognize(self, req, send_json):
        sid = req.get("session_id")
        req_id = req.get("req_id", 0)
        mon_name = req.get("monitor")
        line_ids = [int(x) for x in req.get("line_ids", [])]
        with self.sessions_lock:
            ws = self.sessions.get(sid)
        if ws is None:
            send_json(
                {
                    "event": "ocr_sync",
                    "session_id": sid,
                    "monitor": mon_name,
                    "req_id": req_id,
                    "lines": {},
                }
            )
            return

        with ws.cond:
            target = ws.resolve_monitor(mon_name)
            mdata = ws.monitors.get(target)
            if mdata is None:
                missing = []
                img = lines = words = None
            else:
                missing = [lid for lid in line_ids if lid not in mdata["cache"]]
                img, lines, words = mdata["img"], mdata["lines"], mdata["words"]

        if missing and img is not None:
            with self.engine_lock:
                res = self.engine.recognize_lines(img, lines, words, missing)
            with ws.cond:
                mdata = ws.monitors.get(target)
                if mdata is not None:
                    mdata["cache"].update(res)

        payload_lines = {}
        with ws.cond:
            mdata = ws.monitors.get(target)
            cache = mdata["cache"] if mdata is not None else {}
            for lid in line_ids:
                data = cache.get(lid)
                if data is not None:
                    payload_lines[str(lid)] = {
                        "text": data["text"],
                        "words": {str(wid): txt for wid, txt in data["words"].items()},
                    }
        send_json(
            {
                "event": "ocr_sync",
                "session_id": sid,
                "monitor": target,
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

        if threading.current_thread() is threading.main_thread():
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
        default=os.environ.get(
            "MIK_HINTS_SOCK",
            os.path.join(os.environ.get("XDG_RUNTIME_DIR", "/tmp"), "mik-widget-hints.sock"),
        ),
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
