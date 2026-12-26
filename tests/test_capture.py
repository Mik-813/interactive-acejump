"""Unit tests for multi-monitor discovery, ordering, and mixed-scale coordinate mapping."""
import os
import tempfile
import time
import unittest
from unittest.mock import patch

from daemon.capture import (
    _normalize_hypr_monitors,
    _normalize_sway_outputs,
    box_to_monitor_coords,
    build_monitor_capture_info,
    list_monitors,
    order_monitors,
)


class TestMonitorNormalizationAndOrdering(unittest.TestCase):
    def test_hypr_skips_disabled_handles_mixed_scales_and_rotation(self):
        raw = [
            {
                "name": "DP-1",
                "x": 1536,
                "y": 0,
                "width": 1920,
                "height": 1080,
                "scale": 1.0,
                "transform": 0,
                "focused": False,
                "disabled": False,
            },
            {
                "name": "HDMI-A-1",
                "x": 0,
                "y": 0,
                "width": 1920,
                "height": 1080,
                "scale": 1.25,
                "transform": 0,
                "focused": True,
                "disabled": False,
            },
            {
                "name": "DP-2",
                "x": -1080,
                "y": 0,
                "width": 1920,
                "height": 1080,
                "scale": 1.0,
                "transform": 1,
                "focused": False,
                "disabled": False,
            },
            {
                "name": "eDP-1",
                "x": 0,
                "y": 1080,
                "width": 1920,
                "height": 1080,
                "scale": 1.0,
                "transform": 0,
                "focused": False,
                "disabled": True,
            },
        ]
        mons = order_monitors(_normalize_hypr_monitors(raw))
        # Focused monitor first, disabled skipped, remaining sorted by (x, y, name)
        self.assertEqual([m["name"] for m in mons], ["HDMI-A-1", "DP-2", "DP-1"])
        # HDMI-A-1 at scale 1.25: 1920/1.25 = 1536, 1080/1.25 = 864
        self.assertAlmostEqual(mons[0]["w"], 1536.0)
        self.assertAlmostEqual(mons[0]["h"], 864.0)
        # Rotated DP-2: width/height swapped
        self.assertAlmostEqual(mons[1]["w"], 1080.0)
        self.assertAlmostEqual(mons[1]["h"], 1920.0)

    def test_sway_skips_inactive_and_orders_focused_first(self):
        raw = [
            {
                "name": "HEADLESS-1",
                "active": True,
                "focused": False,
                "scale": 1.25,
                "rect": {"x": 0, "y": 0, "width": 1536, "height": 864},
                "current_mode": {"width": 1920, "height": 1080},
                "transform": "normal",
            },
            {
                "name": "HEADLESS-2",
                "active": True,
                "focused": True,
                "scale": 1.0,
                "rect": {"x": 1536, "y": 0, "width": 1920, "height": 1080},
                "current_mode": {"width": 1920, "height": 1080},
                "transform": "normal",
            },
            {
                "name": "HEADLESS-3",
                "active": False,
                "focused": False,
                "scale": 1.0,
                "rect": {"x": 0, "y": 0, "width": 0, "height": 0},
            },
        ]
        mons = order_monitors(_normalize_sway_outputs(raw))
        self.assertEqual([m["name"] for m in mons], ["HEADLESS-2", "HEADLESS-1"])
        self.assertEqual(mons[1]["w"], 1536.0)
        self.assertEqual(mons[1]["h"], 864.0)


class TestMixedScaleCoordinateMapping(unittest.TestCase):
    def test_hdmi_scaled_125_and_dp_scaled_100(self):
        # User's exact dual-monitor layout: HDMI-A-1 (1920x1080 @ 1.25 -> 1536x864 at x=0)
        # and DP-1 (1920x1080 @ 1.0 -> 1920x1080 at x=1536).
        hdmi = {
            "name": "HDMI-A-1",
            "x": 0.0,
            "y": 0.0,
            "w": 1536.0,
            "h": 864.0,
            "scale": 1.25,
            "focused": True,
        }
        dp = {
            "name": "DP-1",
            "x": 1536.0,
            "y": 0.0,
            "w": 1920.0,
            "h": 1080.0,
            "scale": 1.0,
            "focused": False,
        }
        hdmi_info = build_monitor_capture_info(hdmi, 1920, 1080)
        dp_info = build_monitor_capture_info(dp, 1920, 1080)

        # Native pixel box [1000, 500, 1100, 550] on HDMI-A-1 @ 1.25:
        # local x = 800..880 (w=80), local y = 400..440 (h=40), center = (840, 420)
        hdmi_coords = box_to_monitor_coords([1000.0, 500.0, 1100.0, 550.0], hdmi_info)
        self.assertEqual(hdmi_coords["x"], 800.0)
        self.assertEqual(hdmi_coords["y"], 400.0)
        self.assertEqual(hdmi_coords["w"], 80.0)
        self.assertEqual(hdmi_coords["h"], 40.0)
        self.assertEqual(hdmi_coords["cx"], 840.0)
        self.assertEqual(hdmi_coords["cy"], 420.0)

        # Native pixel box [100, 200, 200, 260] on DP-1 @ 1.0 (offset x=1536):
        # local x = 100..200, global cx = 1536 + 150 = 1686, cy = 230
        dp_coords = box_to_monitor_coords([100.0, 200.0, 200.0, 260.0], dp_info)
        self.assertEqual(dp_coords["x"], 100.0)
        self.assertEqual(dp_coords["y"], 200.0)
        self.assertEqual(dp_coords["cx"], 1686.0)
        self.assertEqual(dp_coords["cy"], 230.0)

    def test_negative_monitor_origin(self):
        left = {
            "name": "DP-2",
            "x": -1920.0,
            "y": -200.0,
            "w": 1920.0,
            "h": 1080.0,
            "scale": 1.0,
            "focused": False,
        }
        info = build_monitor_capture_info(left, 1920, 1080)
        coords = box_to_monitor_coords([10.0, 20.0, 50.0, 60.0], info)
        self.assertEqual(coords["x"], 10.0)
        self.assertEqual(coords["y"], 20.0)
        self.assertEqual(coords["cx"], -1890.0)
        self.assertEqual(coords["cy"], -160.0)


class TestCompositorQueryLimits(unittest.TestCase):
    def test_hanging_or_flooding_query_is_stopped(self):
        for tool, env in (
            ("hyprctl", {"HYPRLAND_INSTANCE_SIGNATURE": "x"}),
            ("swaymsg", {"HYPRLAND_INSTANCE_SIGNATURE": "", "SWAYSOCK": "x"}),
        ):
            for body, error in (("exec sleep 8", TimeoutError), ("exec cat /dev/zero", RuntimeError)):
                with self.subTest(tool=tool, body=body), tempfile.TemporaryDirectory() as d:
                    path = os.path.join(d, tool)
                    with open(path, "w") as f:
                        f.write(f"#!/bin/sh\n{body}\n")
                    os.chmod(path, 0o755)
                    t0 = time.monotonic()
                    with patch.dict(os.environ, {**env, "PATH": d + os.pathsep + os.environ["PATH"]}):
                        with self.assertRaises(error):
                            list_monitors()
                    self.assertLess(time.monotonic() - t0, 4)


if __name__ == "__main__":
    unittest.main()
