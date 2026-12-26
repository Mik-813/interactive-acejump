"""Tests for bounded subprocess execution."""
import time
import unittest

from daemon.proc import ProcessCancelled, run_bounded


class TestRunBounded(unittest.TestCase):
    def test_returns_output(self):
        self.assertEqual(run_bounded(["printf", "hi"], 5, 100), b"hi")

    def test_deadline(self):
        t0 = time.monotonic()
        with self.assertRaises(TimeoutError):
            run_bounded(["sleep", "30"], 0.2, 100)
        self.assertLess(time.monotonic() - t0, 3)

    def test_deadline_applies_after_output_is_closed(self):
        with self.assertRaises(TimeoutError):
            run_bounded(["sh", "-c", "exec >&- 2>&-; exec sleep 30"], 0.3, 100)

    def test_output_limit(self):
        with self.assertRaisesRegex(RuntimeError, "more than 1000 bytes"):
            run_bounded(["yes"], 5, 1000)

    def test_cancel(self):
        t0 = time.monotonic()
        with self.assertRaises(ProcessCancelled):
            run_bounded(["sleep", "30"], 20, 100, lambda: time.monotonic() - t0 > 0.1)
        self.assertLess(time.monotonic() - t0, 3)

    def test_failure_reports_stderr(self):
        with self.assertRaisesRegex(RuntimeError, "status 3: nope"):
            run_bounded(["sh", "-c", "echo nope >&2; exit 3"], 5, 100)


if __name__ == "__main__":
    unittest.main()
