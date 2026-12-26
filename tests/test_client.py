"""Tests for the client process that connects Hints.qml to hintsd."""
import contextlib
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class TestSession(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.sock_path = os.path.join(self.tmpdir.name, "s")
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(self.server.close)
        self.server.bind(self.sock_path)
        self.server.listen(1)
        self.server.settimeout(5)

    def _start_client(self):
        proc = subprocess.Popen(
            [sys.executable, "-m", "daemon.client", "session", "words"],
            cwd=ROOT,
            env={**os.environ, "MIK_HINTS_SOCK": self.sock_path, "PYTHONDONTWRITEBYTECODE": "1"},
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )

        def stop():
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            proc.stdin.close()
            proc.stdout.close()

        self.addCleanup(stop)
        return proc

    def _connect(self):
        proc = self._start_client()
        conn, _ = self.server.accept()
        self.addCleanup(conn.close)
        conn.settimeout(5)
        rfile = conn.makefile("rb")
        self.addCleanup(rfile.close)
        self.assertEqual(json.loads(rfile.readline()), {"cmd": "words"})
        return proc, conn, rfile

    def test_exits_when_daemon_closes_connection(self):
        proc, conn, _ = self._connect()
        conn.sendall(b'{"last": 1}\n')
        conn.shutdown(socket.SHUT_RDWR)
        self.assertNotEqual(proc.wait(timeout=3), 0)
        self.assertEqual(proc.stdout.read(), b'{"last": 1}\n')

    def test_relays_both_ways_until_quit(self):
        proc, conn, rfile = self._connect()
        payload = ('{"text": "' + "é" * 200_000 + '"}\n').encode()
        sender = threading.Thread(target=conn.sendall, args=(payload,))
        sender.start()
        self.assertEqual(proc.stdout.readline(), payload)
        sender.join()
        proc.stdin.write(b'{"cmd": "a"}\n\n{"cmd": "b"}\nquit\n')
        proc.stdin.flush()
        self.assertEqual([json.loads(line)["cmd"] for line in rfile], ["a", "b", "quit"])
        self.assertEqual(proc.wait(timeout=3), 0)

    def test_exits_when_overlay_goes_away(self):
        proc, _, _ = self._connect()
        proc.stdin.close()
        self.assertEqual(proc.wait(timeout=3), 0)

    def test_gives_up_when_daemon_accepts_no_connections(self):
        # A full backlog is what clients see when hintsd is alive but stuck.
        waiting = []
        try:
            while True:
                s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                waiting.append(s)
                s.setblocking(False)
                s.connect(self.sock_path)
        except BlockingIOError:
            pass
        finally:
            for s in waiting:
                self.addCleanup(s.close)
        proc = self._start_client()
        self.assertEqual(proc.wait(timeout=5), 1)
        self.assertEqual(json.loads(proc.stdout.read())["kind"], "error")

    def test_connection_attempts_respect_the_overall_retry_deadline(self):
        from daemon import client

        timeouts = []

        class RefusingSocket:
            def settimeout(self, timeout):
                timeouts.append(timeout)

            def connect(self, _path):
                raise OSError("not listening")

            def close(self):
                pass

        retry_budget = 0.15
        with (
            mock.patch.dict(os.environ, {"MIK_HINTS_SOCK": ""}),
            mock.patch.object(client.socket, "socket", side_effect=lambda *_: RefusingSocket()),
            mock.patch.object(client.subprocess, "run"),
            mock.patch.object(client, "RETRY_S", retry_budget),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            with self.assertRaises(RuntimeError):
                client.connect_or_start(self.sock_path)

        self.assertGreaterEqual(len(timeouts), 2)
        self.assertGreater(timeouts[0], retry_budget)
        self.assertTrue(all(timeout <= retry_budget for timeout in timeouts[1:]))


if __name__ == "__main__":
    unittest.main()
