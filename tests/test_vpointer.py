"""Unit tests for mixed-scale virtual pointer layout extent and coordinate encoding."""
import os
import socket
import struct
import tempfile
import threading
import unittest
from unittest.mock import patch

from daemon.vpointer import SUBPIXEL_SCALE, VirtualPointer, compute_extent, encode_motion_absolute


class TestVirtualPointerMapping(unittest.TestCase):
    def test_mixed_scale_extent_and_coordinates(self):
        # HDMI-A-1: 1920x1080 @ 1.25 -> 1536x864 at (0, 0)
        # DP-1:     1920x1080 @ 1.0  -> 1920x1080 at (1536, 0)
        mons = [
            {"name": "HDMI-A-1", "x": 0.0, "y": 0.0, "w": 1536.0, "h": 864.0, "scale": 1.25},
            {"name": "DP-1", "x": 1536.0, "y": 0.0, "w": 1920.0, "h": 1080.0, "scale": 1.0},
        ]
        ext = compute_extent(mons)
        self.assertEqual(ext, (0.0, 0.0, 3456.0, 1080.0))

        # Midpoint of HDMI-A-1 (768.25, 432.5)
        ix, iy, iw, ih = encode_motion_absolute(768.25, 432.5, ext)
        self.assertEqual((iw, ih), (3456 * SUBPIXEL_SCALE, 1080 * SUBPIXEL_SCALE))
        self.assertAlmostEqual(ix / iw * 3456.0, 768.25, places=2)
        self.assertAlmostEqual(iy / ih * 1080.0, 432.5, places=2)

        # Target on DP-1 (2496.0, 540.0)
        ix2, iy2, iw2, ih2 = encode_motion_absolute(2496.0, 540.0, ext)
        self.assertAlmostEqual(ix2 / iw2 * 3456.0, 2496.0, places=2)
        self.assertAlmostEqual(iy2 / ih2 * 1080.0, 540.0, places=2)

    def test_negative_origin_and_clamping_never_underflows(self):
        mons = [
            {"name": "LEFT", "x": -1920.0, "y": -200.0, "w": 1920.0, "h": 1080.0, "scale": 1.0},
            {"name": "RIGHT", "x": 0.0, "y": 0.0, "w": 1536.0, "h": 864.0, "scale": 1.25},
        ]
        ext = compute_extent(mons)
        self.assertEqual(ext, (-1920.0, -200.0, 3456.0, 1080.0))

        # Target inside LEFT monitor
        ix, iy, iw, ih = encode_motion_absolute(-1000.0, 0.0, ext)
        self.assertEqual(ix, 920 * SUBPIXEL_SCALE)
        self.assertEqual(iy, 200 * SUBPIXEL_SCALE)

        # Out-of-bounds coordinates clamp safely to [0, iw] / [0, ih]
        ix_lo, iy_lo, _, _ = encode_motion_absolute(-5000.0, -5000.0, ext)
        self.assertEqual((ix_lo, iy_lo), (0, 0))
        ix_hi, iy_hi, iw_hi, ih_hi = encode_motion_absolute(9999.0, 9999.0, ext)
        self.assertEqual((ix_hi, iy_hi), (iw_hi, ih_hi))


class TestCompositorFailures(unittest.TestCase):
    def connect(self, reply, close):
        """Run VirtualPointer against a fake compositor; return the exception it raised."""
        with tempfile.TemporaryDirectory() as d, socket.socket(socket.AF_UNIX) as srv:
            srv.bind(os.path.join(d, "wl"))
            srv.listen(1)
            done = threading.Event()

            def serve():
                conn, _ = srv.accept()
                with conn:
                    conn.sendall(reply)
                    if close:
                        conn.shutdown(socket.SHUT_WR)
                    done.wait(10)

            result = []

            def run():
                try:
                    VirtualPointer()
                except Exception as e:
                    result.append(e)

            env = {"XDG_RUNTIME_DIR": d, "WAYLAND_DISPLAY": "wl"}
            with patch.dict(os.environ, env), patch(
                "daemon.vpointer.ROUNDTRIP_TIMEOUT_S", 0.5, create=True
            ):
                threading.Thread(target=serve, daemon=True).start()
                client = threading.Thread(target=run, daemon=True)
                client.start()
                client.join(3)
                stuck = client.is_alive()
                done.set()
            self.assertFalse(stuck, "still waiting for the compositor")
            return result[0]

    def test_close_in_the_middle_of_a_message(self):
        self.assertIn("closed", str(self.connect(struct.pack("<II", 2, 64 << 16), close=True)))

    def test_message_size_below_the_header(self):
        self.assertIn("malformed", str(self.connect(struct.pack("<II", 9, 0), close=False)))

    def test_silent_compositor(self):
        self.assertIsInstance(self.connect(b"", close=False), TimeoutError)


if __name__ == "__main__":
    unittest.main()
