"""Tests for run.sh against a throwaway MIK_HINTS_HOME and a local HTTP server."""
import http.server
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def write_script(path, body):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(body)
    os.chmod(path, 0o755)


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        pass


class TestSetupDownloads(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = os.path.join(self.tmp.name, "home")
        self.stop = threading.Event()
        self.sent = 0
        test = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()  # no Content-Length
                if test.mode == "stall":
                    self.wfile.write(b"x")
                    self.wfile.flush()
                    test.stop.wait(30)
                    return
                chunk = b"\0" * (1 << 20)
                while test.sent < 400 and not test.stop.is_set():
                    self.wfile.write(chunk)
                    test.sent += 1

            def log_message(self, *args):
                pass

        self.srv = Server(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        # Real curl, but every https URL points at the local server.
        write_script(
            os.path.join(self.tmp.name, "bin", "curl"),
            "#!/usr/bin/env bash\nargs=()\n"
            f'for a in "$@"; do case "$a" in https://*) a="http://127.0.0.1:{self.srv.server_port}/f" ;; esac; args+=("$a"); done\n'
            f'exec {shutil.which("curl")} "${{args[@]}}"\n',
        )

    def tearDown(self):
        self.stop.set()
        self.srv.shutdown()
        self.srv.server_close()
        self.tmp.cleanup()

    def setup_cmd(self, deadline="60", setup_deadline="60"):
        env = dict(
            os.environ,
            MIK_HINTS_HOME=self.home,
            MIK_HINTS_DOWNLOAD_DEADLINE=deadline,
            MIK_HINTS_SETUP_DEADLINE=setup_deadline,
            XDG_RUNTIME_DIR=self.tmp.name,
            XDG_CONFIG_HOME=os.path.join(self.tmp.name, "config"),
            PATH=os.path.join(self.tmp.name, "bin") + os.pathsep + os.environ["PATH"],
        )
        return subprocess.run(
            [os.path.join(ROOT, "run.sh"), "setup"], env=env, capture_output=True, text=True, timeout=20
        )

    def install_fake_uv_and_python(self):
        write_script(os.path.join(self.home, "bin", "uv"), "#!/bin/sh\nexit 0\n")
        write_script(os.path.join(self.home, "venv", "bin", "python"), "#!/bin/sh\necho 3.12.16\n")

    def assert_no_files(self, sub):
        self.assertEqual(os.listdir(os.path.join(self.home, sub)), [])

    def test_oversized_model_is_cut_off(self):
        self.install_fake_uv_and_python()
        self.mode = "flood"
        res = self.setup_cmd()
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("exceeded", res.stderr)
        self.assertLess(self.sent, 200)
        self.assert_no_files("models")

    def test_oversized_uv_archive_is_cut_off(self):
        self.mode = "flood"
        res = self.setup_cmd()
        self.assertNotEqual(res.returncode, 0)
        self.assertLess(self.sent, 100)
        self.assert_no_files("bin")

    def test_stalled_model_download_hits_the_deadline(self):
        self.install_fake_uv_and_python()
        self.mode = "stall"
        res = self.setup_cmd(deadline="1")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("timed out", res.stderr)
        self.assert_no_files("models")

    def test_stalled_dependency_install_hits_the_deadline(self):
        self.install_fake_uv_and_python()
        write_script(os.path.join(self.home, "bin", "uv"), "#!/bin/sh\nexec sleep 15\n")
        start = time.monotonic()
        res = self.setup_cmd(setup_deadline="1")
        self.assertLess(time.monotonic() - start, 8)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("did not finish within 1 seconds", res.stderr)

    def test_stalled_ocr_model_fetch_hits_the_deadline(self):
        self.install_fake_uv_and_python()
        write_script(
            os.path.join(self.home, "venv", "bin", "python"),
            '#!/bin/sh\ncase "$2" in *RapidOCR*) exec sleep 15 ;; esac\necho 3.12.16\n',
        )
        write_script(os.path.join(self.home, "models", "icon_detect_v2.onnx"), "")
        res = self.setup_cmd(setup_deadline="1")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("RapidOCR models did not finish", res.stderr)

    def test_oversized_dependency_file_is_refused(self):
        self.install_fake_uv_and_python()
        big = os.path.join(self.home, "big")
        # A sparse file: over the limit without using disk space.
        write_script(os.path.join(self.home, "bin", "uv"), f"#!/bin/sh\nexec truncate -s 2G {big}\n")
        res = self.setup_cmd()
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("Installing dependencies failed", res.stderr)
        self.assertEqual(os.path.getsize(big), 0)


FAKE_DAEMON = """import os, socket, sys, time
with open(os.environ["FAKE_PIDS"], "a") as f:
    f.write(f"{os.getpid()}\\n")
time.sleep(0.5)
s = socket.socket(socket.AF_UNIX)
s.bind(sys.argv[sys.argv.index("--socket") + 1])
time.sleep(30)
"""


class TestDaemonControl(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        home = os.path.join(d, "home")
        self.pids_file = os.path.join(d, "pids")
        self.pid_file = os.path.join(d, "mik-widget-hints.pid")
        fake = os.path.join(d, "fake.py")
        write_script(fake, FAKE_DAEMON)
        write_script(
            os.path.join(home, "venv", "bin", "python"), f'#!/bin/sh\nexec {sys.executable} {fake} "$@"\n'
        )
        write_script(os.path.join(home, "models", "icon_detect_v2.onnx"), "")
        self.env = dict(
            os.environ,
            MIK_HINTS_HOME=home,
            XDG_RUNTIME_DIR=d,
            XDG_CONFIG_HOME=os.path.join(d, "config"),
            FAKE_PIDS=self.pids_file,
        )

    def tearDown(self):
        for pid in self.started():
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        self.tmp.cleanup()

    def started(self):
        if not os.path.exists(self.pids_file):
            return []
        with open(self.pids_file) as f:
            return [int(x) for x in f.read().split()]

    def popen(self, cmd):
        return subprocess.Popen(
            [os.path.join(ROOT, "run.sh"), cmd],
            env=self.env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    def test_concurrent_starts_launch_one_daemon(self):
        procs = [self.popen("start") for _ in range(4)]
        self.assertEqual([p.wait(timeout=20) for p in procs], [0] * 4)
        self.assertEqual(len(self.started()), 1)
        # The daemon must not hold the lock, or stop would block here.
        self.assertEqual(self.popen("stop").wait(timeout=10), 0)
        self.assertFalse(os.path.exists(f"/proc/{self.started()[0]}"))

    def test_stale_pid_file_does_not_hit_another_process(self):
        other = subprocess.Popen(["sleep", "30"])
        try:
            with open(self.pid_file, "w") as f:
                f.write(f"{other.pid}\n")
            self.assertEqual(self.popen("stop").wait(timeout=10), 0)
            self.assertIsNone(other.poll())

            with open(self.pid_file, "w") as f:
                f.write(f"{other.pid}\n")
            self.assertEqual(self.popen("start").wait(timeout=20), 0)
            self.assertEqual(len(self.started()), 1)
        finally:
            other.kill()
            other.wait()


if __name__ == "__main__":
    unittest.main()
