"""Drives the real Hints.qml with a fake client.

Opens overlays and types keys, so it only runs when asked to, inside a headless sway:
    MIK_HINTS_OVERLAY_TESTS=1 python -m unittest tests.test_overlay
Needs qs, wtype and swaymsg.
"""
import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HARNESS = os.path.join(ROOT, "tests", "overlay")
LOADING_MS = 1500


def swaymsg(*args):
    res = subprocess.run(["swaymsg", *args], capture_output=True, text=True, timeout=10)
    return res.stdout


def outputs():
    return {o["name"] for o in json.loads(swaymsg("-r", "-t", "get_outputs"))}


@unittest.skipUnless(os.environ.get("MIK_HINTS_OVERLAY_TESTS") == "1", "opt-in: needs a headless sway")
class TestOverlay(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if any(not name.startswith("HEADLESS-") for name in outputs()):
            raise unittest.SkipTest("refusing to run on a real display")
        before = outputs()
        swaymsg("create_output")
        cls.second = (outputs() - before).pop()

        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = cls.tmp.name
        shutil.copytree(HARNESS, cls.dir, dirs_exist_ok=True)
        os.makedirs(os.path.join(cls.dir, "plugin", "daemon"))
        overlay = os.environ.get("MIK_HINTS_OVERLAY_QML", os.path.join(ROOT, "Hints.qml"))
        shutil.copy(overlay, os.path.join(cls.dir, "plugin", "Hints.qml"))
        shutil.move(os.path.join(cls.dir, "fake_client.py"), os.path.join(cls.dir, "plugin", "daemon", "client.py"))
        os.makedirs(os.path.join(cls.dir, "bin"))
        for tool in ("notify-send", "wl-copy"):
            path = os.path.join(cls.dir, "bin", tool)
            with open(path, "w") as f:
                f.write(f'#!/bin/sh\necho "{tool} $*" >> "$HINTS_TEST_DIR/calls"\n')
            os.chmod(path, 0o755)
        env = {
            **os.environ,
            "PATH": os.path.join(cls.dir, "bin") + ":" + os.environ["PATH"],
            "HINTS_TEST_DIR": cls.dir,
            "HINTS_TEST_SECOND": cls.second,
            "HINTS_TEST_TIMEOUT_MS": str(LOADING_MS),
            "XDG_CACHE_HOME": os.path.join(cls.dir, "cache"),
            "XDG_STATE_HOME": os.path.join(cls.dir, "state"),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        cls.shell_qml = os.path.join(cls.dir, "shell.qml")
        cls.log = open(os.path.join(cls.dir, "log"), "w")
        cls.qs = subprocess.Popen(["qs", "-p", cls.shell_qml], env=env, stdout=cls.log, stderr=cls.log)
        deadline = time.monotonic() + 15
        while not cls.call("state"):
            if time.monotonic() > deadline:
                cls.tearDownClass()
                raise RuntimeError("quickshell did not start")
            time.sleep(0.2)

    @classmethod
    def tearDownClass(cls):
        cls.qs.terminate()
        cls.qs.wait(timeout=10)
        cls.log.close()
        if cls.second in outputs():
            swaymsg("output", cls.second, "unplug")
        cls.tmp.cleanup()

    @classmethod
    def call(cls, *args):
        res = subprocess.run(
            ["qs", "ipc", "-p", cls.shell_qml, "call", "test", *args], capture_output=True, text=True, timeout=10
        )
        return res.stdout.strip()

    def setUp(self):
        self.addCleanup(self._settle)

    def _settle(self):
        self.call("close")
        time.sleep(0.4)

    def read(self, name):
        with open(os.path.join(self.dir, name)) as f:
            return f.read()

    def state(self):
        return json.loads(self.call("state"))

    def set_scenario(self, name):
        for path, text in (("scenario", name), ("client.log", ""), ("calls", "")):
            with open(os.path.join(self.dir, path), "w") as f:
                f.write(text)

    def open(self, scenario, mode="words", wait="hints"):
        self.set_scenario(scenario)
        self.call("open", mode)
        if wait:
            self.wait_phase(wait)
            time.sleep(0.3)  # keyboard focus arrives after the surface is mapped

    def wait_phase(self, phase, timeout=3.0):
        deadline = time.monotonic() + timeout
        while (now := self.state()["phase"]) != phase:
            if time.monotonic() > deadline:
                self.fail(f"phase is still {now!r}, expected {phase!r}")
            time.sleep(0.05)

    def keys(self, *args):
        subprocess.run(["wtype", "-s", "300", *args, "-s", "200"], check=True, timeout=15)
        time.sleep(0.2)

    # --- loading and answers that never come (#13, #8)

    def test_silent_client_times_out(self):
        self.open("silent", wait="loading")
        self.wait_phase("idle", 4)
        self.assertIn("notify-send", self.read("calls"))

    def test_daemon_start_gets_more_time(self):
        self.open("starting", wait="loading")
        time.sleep(LOADING_MS / 1000 + 0.7)
        self.assertEqual(self.state()["phase"], "loading")

    def test_client_exit_while_loading_is_reported(self):
        self.open("exit", wait=None)
        self.wait_phase("idle")
        time.sleep(0.2)
        self.assertIn("notify-send", self.read("calls"))

    def test_error_reason_is_shown_once(self):
        self.open("error", wait=None)
        time.sleep(0.8)
        self.assertEqual(self.read("calls").count("notify-send"), 1)
        self.assertIn("specific reason", self.read("calls"))

    def test_nothing_found_and_last_monitor_silent(self):
        self.open("empty_then_silent", wait=None)
        self.wait_phase("idle", 5)
        self.assertIn("notify-send", self.read("calls"))

    def test_nothing_found_and_last_monitor_failed(self):
        self.open("empty_then_scan_done", wait=None)
        self.wait_phase("idle", 1)
        time.sleep(0.2)
        self.assertIn("No words found", self.read("calls"))

    def test_shown_hints_stay_when_last_monitor_is_silent(self):
        self.open("partial")
        time.sleep(LOADING_MS / 1000 + 0.7)
        self.assertEqual(self.state()["phase"], "hints")

    def test_unanswered_click_times_out_and_stops_client(self):
        self.open("ok", "elements")
        self.call("type", "s")
        self.wait_phase("idle", 4)
        time.sleep(0.4)
        self.assertIn("in quit", self.read("client.log"))

    def test_close_while_clicking_stops_client(self):
        self.open("ok", "elements")
        self.call("type", "s")
        time.sleep(0.3)
        self.call("close")
        time.sleep(0.4)
        self.assertIn("in quit", self.read("client.log"))

    def test_unanswered_copy_times_out(self):
        self.open("ok")
        self.call("type", "s")
        self.call("copy")
        self.wait_phase("idle", 4)
        self.assertIn("notify-send", self.read("calls"))

    def test_client_exit_while_shown_is_reported(self):
        self.open("exit_after")
        self.wait_phase("idle", 3)
        time.sleep(0.2)
        self.assertIn("notify-send", self.read("calls"))

    # --- monitors that are gone (#12)

    def test_only_monitor_is_gone(self):
        self.open("gone", wait=None)
        self.wait_phase("idle", 1)

    def test_first_monitor_is_gone(self):
        self.open("gone_first")
        self.keys("-k", "Escape")
        self.assertEqual(self.state()["phase"], "idle")

    def test_monitor_unplugged_during_word_selection(self):
        self.open("second_screen")
        self.call("type", "s")
        self.wait_phase("wordselect")
        swaymsg("output", self.second, "unplug")
        try:
            self.wait_phase("idle")
        finally:
            before = outputs()
            swaymsg("create_output")
            type(self).second = (outputs() - before).pop()

    # --- keyboard input (#15)

    def test_held_hint_key_types_once(self):
        self.open("two_letter", "elements")
        self.keys("-P", "s", "-s", "1000", "-p", "s")
        state = self.state()
        self.assertEqual((state["phase"], state["typed"]), ("hints", "s"))
        self.assertNotIn("click", self.read("client.log"))

    def test_key_held_into_word_selection_does_not_move(self):
        self.open("two_words")
        self.keys("-P", "l", "-s", "1000", "-p", "l")
        state = self.state()
        self.assertEqual((state["phase"], state["cursor"]), ("wordselect", 0))

    def test_held_motion_repeats(self):
        self.open("two_words")
        self.call("type", "l")
        self.keys("-P", "l", "-s", "1000", "-p", "l")
        self.assertEqual(self.state()["cursor"], 2)

    def test_held_backspace_does_not_close(self):
        self.open("two_letter")
        self.call("type", "s")
        self.keys("-P", "BackSpace", "-s", "1000", "-p", "BackSpace")
        state = self.state()
        self.assertEqual((state["phase"], state["typed"]), ("hints", ""))

    # --- recognized text (#17)

    def test_preview_when_nothing_is_recognized(self):
        for scenario in ("empty_ocr", "failed_ocr"):
            with self.subTest(scenario):
                self.open(scenario)
                self.call("type", "s")
                self.assertEqual(self.state()["preview"], "No text recognized")
                self._settle()

    def test_preview_while_reading(self):
        self.open("ok")
        self.call("type", "s")
        self.assertEqual(self.state()["preview"], "Reading...")

    # --- switching modes (#18)

    def test_mode_switch_ignores_old_client(self):
        self.open("late_output")
        self.set_scenario("ok")
        self.call("open", "elements")
        time.sleep(0.8)
        state = self.state()
        self.assertEqual((state["mode"], state["labels"]), ("elements", ["s"]))


if __name__ == "__main__":
    unittest.main()
