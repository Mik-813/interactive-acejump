"""Tests for run.sh against a throwaway MIK_HINTS_HOME and a local HTTP server."""
import http.server
import os
import shutil
import subprocess
import tempfile
import threading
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

    def setup_cmd(self, deadline="60"):
        env = dict(
            os.environ,
            MIK_HINTS_HOME=self.home,
            MIK_HINTS_DOWNLOAD_DEADLINE=deadline,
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


if __name__ == "__main__":
    unittest.main()
