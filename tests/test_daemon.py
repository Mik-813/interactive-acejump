"""Unit tests for streaming multi-monitor HintsDaemon protocol, cancellation, and OCR sync."""
import json
import os
import socket
import stat
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import numpy as np

from daemon.capture import build_monitor_capture_info
from daemon.hintsd import HintsDaemon, MAX_REQUEST_BYTES


class FakeEngine:
    def __init__(self, second_monitor_gate=None):
        self.second_monitor_gate = second_monitor_gate
        self.detect_calls = 0

    def providers_info(self):
        return {"icon_detect": ["CPUExecutionProvider"]}

    def detect_elements(self, img):
        self.detect_calls += 1
        if self.detect_calls == 2 and self.second_monitor_gate is not None:
            self.second_monitor_gate.wait(timeout=3.0)
        # Return two boxes in native image pixel coords
        boxes = [[100.0, 100.0, 200.0, 150.0], [300.0, 200.0, 400.0, 260.0]]
        return boxes, {"icon_ms": 1.0, "text_det_ms": 1.0}

    def detect_words(self, img):
        self.detect_calls += 1
        if self.detect_calls == 2 and self.second_monitor_gate is not None:
            self.second_monitor_gate.wait(timeout=3.0)
        lines = [{"id": 0, "px_rect": [100.0, 100.0, 400.0, 130.0], "word_ids": [0, 1]}]
        words = [
            {"id": 0, "line_id": 0, "px_rect": [100.0, 100.0, 220.0, 130.0]},
            {"id": 1, "line_id": 0, "px_rect": [250.0, 100.0, 400.0, 130.0]},
        ]
        return lines, words, {"text_det_ms": 1.0}

    def recognize_lines(self, img, lines, words, line_ids):
        # Differentiate monitor text via pixel value encoded into dummy image
        tag = "HDMI" if int(img[0, 0, 0]) == 1 else "DP"
        out = {}
        for lid in line_ids:
            out[lid] = {
                "text": f"{tag} hello",
                "words": {0: tag, 1: "hello"},
            }
        return out


class TestDaemonStreaming(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.sock_path = os.path.join(self.tmpdir.name, "hints-test.sock")
        self.mons = [
            {
                "name": "HDMI-A-1",
                "x": 0.0,
                "y": 0.0,
                "w": 1536.0,
                "h": 864.0,
                "scale": 1.25,
                "focused": True,
            },
            {
                "name": "DP-1",
                "x": 1536.0,
                "y": 0.0,
                "w": 1920.0,
                "h": 1080.0,
                "scale": 1.0,
                "focused": False,
            },
        ]

    def tearDown(self):
        self.tmpdir.cleanup()

    def _start_daemon(self, engine):
        daemon = HintsDaemon(self.sock_path, self.tmpdir.name, engine=engine)
        t = threading.Thread(target=daemon.serve, daemon=True)
        t.start()
        # The socket file appears before the daemon listens on it, so probe with a connection.
        for _ in range(100):
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                try:
                    probe.connect(self.sock_path)
                    return daemon, t
                except OSError:
                    time.sleep(0.02)
        self.fail("daemon did not start listening")

    def _fake_capture(self, mon, cancelled=None):
        val = 1 if mon["name"] == "HDMI-A-1" else 2
        img = np.full((1080, 1920, 3), val, dtype=np.uint8)
        return img, build_monitor_capture_info(mon, 1920, 1080), 5.0

    def test_elements_streams_focused_first_and_allows_click_while_secondary_scans(self):
        gate = threading.Event()
        engine = FakeEngine(second_monitor_gate=gate)
        daemon, thread = self._start_daemon(engine)
        clicked = []

        def fake_click(x, y, hover_only=False):
            clicked.append((x, y, hover_only))

        try:
            with patch("daemon.hintsd.list_monitors", return_value=self.mons), patch(
                "daemon.capture.capture_monitor", side_effect=self._fake_capture
            ), patch("daemon.hintsd.vpointer.click", side_effect=fake_click):
                cli = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                cli.settimeout(3.0)
                cli.connect(self.sock_path)
                rfile = cli.makefile("r", encoding="utf-8")

                cli.sendall(b'{"cmd":"elements"}\n')
                # First monitor arrives immediately even though second monitor is blocked on gate!
                msg0 = json.loads(rfile.readline())
                self.assertEqual(msg0["kind"], "elements")
                self.assertEqual(msg0["monitor"]["name"], "HDMI-A-1")
                self.assertEqual(msg0["monitor_index"], 0)
                self.assertEqual(msg0["monitor_count"], 2)
                self.assertFalse(msg0["done"])
                # Scale 1.25 check: [100,100,200,150] px -> [80,80,80,40] logical, cx=120, cy=100
                self.assertEqual(msg0["items"][0]["rect"], [80.0, 80.0, 80.0, 40.0])
                self.assertEqual(msg0["items"][0]["cx"], 120.0)
                self.assertEqual(msg0["items"][0]["cy"], 100.0)

                # User clicks on monitor 0 BEFORE monitor 1 finishes scanning
                cli.sendall(
                    json.dumps(
                        {
                            "cmd": "click",
                            "x": msg0["items"][0]["cx"],
                            "y": msg0["items"][0]["cy"],
                            "hover_only": False,
                        }
                    ).encode("utf-8")
                    + b"\n"
                )
                click_ack = json.loads(rfile.readline())
                self.assertEqual(click_ack, {"done": "click", "ok": True})
                self.assertEqual(clicked, [(120.0, 100.0, False)])

                gate.set()
                cli.sendall(b'{"cmd":"quit"}\n')
                rfile.close()
                cli.close()
        finally:
            gate.set()
            daemon.shutdown_event.set()
            thread.join(timeout=2.0)

    def test_words_streams_both_monitors_with_disjoint_labels_and_per_monitor_ocr(self):
        engine = FakeEngine()
        daemon, thread = self._start_daemon(engine)
        try:
            with patch("daemon.hintsd.list_monitors", return_value=self.mons), patch(
                "daemon.capture.capture_monitor", side_effect=self._fake_capture
            ):
                cli = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                cli.settimeout(3.0)
                cli.connect(self.sock_path)
                rfile = cli.makefile("r", encoding="utf-8")

                cli.sendall(b'{"cmd":"words"}\n')
                m0 = json.loads(rfile.readline())
                m1 = json.loads(rfile.readline())

                self.assertEqual(m0["monitor"]["name"], "HDMI-A-1")
                self.assertFalse(m0["done"])
                self.assertEqual(m1["monitor"]["name"], "DP-1")
                self.assertTrue(m1["done"])
                self.assertEqual(m0["session_id"], m1["session_id"])

                # Labels across monitors are disjoint
                l0 = {it["label"] for it in m0["items"]}
                l1 = {it["label"] for it in m1["items"]}
                self.assertTrue(l0.isdisjoint(l1))

                # Recognize on DP-1 specifically returns DP text, not HDMI text
                cli.sendall(
                    json.dumps(
                        {
                            "cmd": "recognize",
                            "session_id": m1["session_id"],
                            "monitor": "DP-1",
                            "line_ids": [0],
                            "req_id": 7,
                        }
                    ).encode("utf-8")
                    + b"\n"
                )
                ocr_msg = json.loads(rfile.readline())
                self.assertEqual(ocr_msg["event"], "ocr_sync")
                self.assertEqual(ocr_msg["monitor"], "DP-1")
                self.assertEqual(ocr_msg["req_id"], 7)
                self.assertEqual(ocr_msg["lines"]["0"]["text"], "DP hello")

                # Recognize on HDMI-A-1 returns HDMI text
                cli.sendall(
                    json.dumps(
                        {
                            "cmd": "recognize",
                            "session_id": m0["session_id"],
                            "monitor": "HDMI-A-1",
                            "line_ids": [0],
                            "req_id": 8,
                        }
                    ).encode("utf-8")
                    + b"\n"
                )
                ocr_msg2 = json.loads(rfile.readline())
                self.assertEqual(ocr_msg2["event"], "ocr_sync")
                self.assertEqual(ocr_msg2["monitor"], "HDMI-A-1")
                self.assertEqual(ocr_msg2["lines"]["0"]["text"], "HDMI hello")

                cli.sendall(b'{"cmd":"quit"}\n')
                rfile.close()
                cli.close()
        finally:
            daemon.shutdown_event.set()
            thread.join(timeout=2.0)

    def test_replaced_and_closed_scans_leave_no_grim_running(self):
        bin_dir = os.path.join(self.tmpdir.name, "bin")
        pid_dir = os.path.join(self.tmpdir.name, "pids")
        os.makedirs(bin_dir)
        os.makedirs(pid_dir)
        grim = os.path.join(bin_dir, "grim")
        with open(grim, "w") as f:
            f.write(f'#!/bin/sh\nsleep 60 &\n: >"{pid_dir}/$$"\n: >"{pid_dir}/$!"\nwait\n')
        os.chmod(grim, os.stat(grim).st_mode | stat.S_IXUSR)

        def started():
            return [int(p) for p in os.listdir(pid_dir)]

        def alive():
            return [p for p in started() if os.path.exists(f"/proc/{p}")]

        def wait_for(cond, timeout=3.0):
            end = time.monotonic() + timeout
            while time.monotonic() < end and not cond():
                time.sleep(0.02)
            return cond()

        mons = [dict(m, phys_w=1920, phys_h=1080) for m in self.mons]
        daemon, thread = self._start_daemon(FakeEngine())
        try:
            with patch("daemon.hintsd.list_monitors", return_value=mons), patch.dict(
                os.environ, {"PATH": bin_dir + os.pathsep + os.environ["PATH"]}
            ):
                cli = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                cli.connect(self.sock_path)
                for i in range(5):
                    cli.sendall(b'{"cmd":"words"}\n' if i % 2 else b'{"cmd":"elements"}\n')
                    # Two monitors, each a grim plus the helper it spawned
                    self.assertTrue(wait_for(lambda: len(started()) == 4 * (i + 1)))
                    self.assertTrue(wait_for(lambda: len(alive()) <= 4), f"scan {i}: {alive()}")
                cli.close()
                self.assertTrue(wait_for(lambda: not alive()), f"survivors: {alive()}")
        finally:
            for pid in alive():
                os.kill(pid, 9)
            daemon.shutdown_event.set()
            thread.join(timeout=2.0)

    def _client(self):
        cli = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        cli.settimeout(3.0)
        cli.connect(self.sock_path)
        rfile = cli.makefile("r", encoding="utf-8")
        self.addCleanup(cli.close)
        self.addCleanup(rfile.close)

        def send(obj):
            cli.sendall((obj if isinstance(obj, str) else json.dumps(obj)).encode() + b"\n")

        return send, lambda: json.loads(rfile.readline())

    def _run_daemon(self, engine, capture=None):
        daemon, thread = self._start_daemon(engine)
        self.addCleanup(thread.join, 2.0)
        self.addCleanup(daemon.shutdown_event.set)
        for p in (
            patch("daemon.hintsd.list_monitors", return_value=self.mons),
            patch("daemon.capture.capture_monitor", side_effect=capture or self._fake_capture),
        ):
            p.start()
            self.addCleanup(p.stop)
        return self._client()

    def test_malformed_requests_get_an_error_and_keep_the_connection(self):
        send, recv = self._run_daemon(FakeEngine())
        for bad in (
            "[1]",
            "5",
            "null",
            "[" * 100000,
            {"cmd": ["words"]},
            {"cmd": "prioritize", "radius": "x"},
            '{"cmd": "prioritize", "radius": Infinity}',
            {"cmd": "prioritize", "session_id": []},
            {"cmd": "close_session", "session_id": {}},
            {"cmd": "recognize", "line_ids": ["a"]},
            {"cmd": "recognize", "line_ids": None},
        ):
            with self.subTest(str(bad)[:60]):
                send(bad)
                self.assertEqual(recv()["kind"], "error")
                send({"cmd": "ping"})
                self.assertTrue(recv()["ok"])

    def test_oversized_request_closes_only_its_client_connection(self):
        daemon, thread = self._start_daemon(FakeEngine())
        self.addCleanup(thread.join, 2.0)
        self.addCleanup(daemon.shutdown_event.set)
        bad = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(bad.close)
        bad.settimeout(3.0)
        bad.connect(self.sock_path)
        reader = bad.makefile("rb")
        self.addCleanup(reader.close)

        bad.sendall(b"x" * (MAX_REQUEST_BYTES + 1))
        error = json.loads(reader.readline())
        self.assertEqual(error["kind"], "error")
        self.assertIn("size limit", error["message"])
        self.assertEqual(reader.readline(), b"")

        send, recv = self._client()
        send({"cmd": "ping"})
        self.assertTrue(recv()["ok"])

    def test_huge_prioritize_radius_is_clamped(self):
        send, recv = self._run_daemon(FakeEngine())
        send({"cmd": "words"})
        sid = recv()["session_id"]
        recv()
        with patch("daemon.hintsd.WordSession.enqueue_around") as enqueue:
            send({"cmd": "prioritize", "session_id": sid, "line_id": 0, "radius": 30000000})
            send({"cmd": "ping"})
            recv()
        self.assertLessEqual(enqueue.call_args.kwargs["radius"], 64)

    def test_scan_finishes_when_the_last_monitor_fails(self):
        def last_capture_fails(mon, cancelled=None):
            if mon["name"] == "DP-1":
                raise RuntimeError("output is gone")
            return self._fake_capture(mon)

        send, recv = self._run_daemon(FakeEngine(), last_capture_fails)
        for mode in ("elements", "words"):
            with self.subTest(mode):
                send({"cmd": mode})
                first = recv()
                self.assertFalse(first["done"])
                self.assertEqual(
                    recv(), {"event": "scan_done", "session_id": first["session_id"], "done": True}
                )

    def test_detection_failure_on_one_monitor_does_not_stop_the_others(self):
        engine = FakeEngine()
        detect = engine.detect_words
        calls = []

        def first_fails(img):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("out of memory")
            return detect(img)

        engine.detect_words = first_fails
        send, recv = self._run_daemon(engine)
        send({"cmd": "words"})
        msg = recv()
        self.assertEqual(msg["monitor"]["name"], "DP-1")
        self.assertTrue(msg["done"])

    def test_recognition_continues_after_a_failure(self):
        engine = FakeEngine()
        recognize = engine.recognize_lines
        fail = threading.Event()

        def flaky(*args):
            if fail.is_set():
                fail.clear()
                raise RuntimeError("inference failed")
            return recognize(*args)

        engine.recognize_lines = flaky
        send, recv = self._run_daemon(engine)
        send({"cmd": "words"})
        sid = recv()["session_id"]
        recv()

        prioritize = {"cmd": "prioritize", "session_id": sid, "monitor": "DP-1", "line_id": 0}
        fail.set()
        send(prioritize)
        msg = recv()
        self.assertEqual((msg["lines"], msg["failed"]), ({}, [0]))
        send(prioritize)
        self.assertEqual(recv()["lines"]["0"]["text"], "DP hello")

        copy = {"cmd": "recognize", "session_id": sid, "monitor": "HDMI-A-1", "line_ids": [0], "req_id": 3}
        fail.set()
        send(copy)
        msg = recv()
        self.assertEqual((msg["event"], msg["req_id"], msg["lines"]), ("ocr_sync", 3, {}))
        send(copy)
        self.assertEqual(recv()["lines"]["0"]["text"], "HDMI hello")


if __name__ == "__main__":
    unittest.main()
