"""Unit tests for native-resolution tiling, NMS, and text box merging in daemon.detectors."""
import unittest
from unittest.mock import MagicMock

import numpy as np

from daemon.detectors import VisionEngine, compute_tiles, merge_tiled_text_boxes, nms_boxes


class TestComputeTiles(unittest.TestCase):
    def test_single_pass_at_or_below_tile_size(self):
        self.assertEqual(compute_tiles(1920, 1080, tile_size=1920, overlap=192), [(0, 0, 1920, 1080)])
        self.assertEqual(compute_tiles(1280, 720, tile_size=1920, overlap=192), [(0, 0, 1280, 720)])
        self.assertEqual(compute_tiles(1080, 1920, tile_size=1920, overlap=192), [(0, 0, 1080, 1920)])

    def test_oversized_display_tiles_cover_full_extent_with_overlap(self):
        tiles = compute_tiles(3840, 2160, tile_size=1920, overlap=192)
        self.assertGreater(len(tiles), 1)
        for x0, y0, x1, y1 in tiles:
            self.assertGreaterEqual(x0, 0)
            self.assertGreaterEqual(y0, 0)
            self.assertLessEqual(x1, 3840)
            self.assertLessEqual(y1, 2160)
            self.assertLessEqual(x1 - x0, 1920)
            self.assertLessEqual(y1 - y0, 1920)
        xs = sorted({(x0, x1) for x0, _, x1, _ in tiles})
        ys = sorted({(y0, y1) for _, y0, _, y1 in tiles})
        self.assertEqual(xs[0][0], 0)
        self.assertEqual(xs[-1][1], 3840)
        self.assertEqual(ys[0][0], 0)
        self.assertEqual(ys[-1][1], 2160)
        for (a0, a1), (b0, b1) in zip(xs, xs[1:]):
            self.assertGreaterEqual(a1 - b0, 192)
        for (a0, a1), (b0, b1) in zip(ys, ys[1:]):
            self.assertGreaterEqual(a1 - b0, 192)

    def test_empty_dimensions(self):
        self.assertEqual(compute_tiles(0, 1080), [])
        self.assertEqual(compute_tiles(1920, 0), [])


class TestNmsBoxes(unittest.TestCase):
    def test_suppresses_duplicate_across_tiles_keeping_higher_score(self):
        boxes = [
            [100.0, 200.0, 140.0, 230.0],
            [102.0, 201.0, 141.0, 231.0],
            [500.0, 200.0, 540.0, 230.0],
        ]
        scores = [0.6, 0.9, 0.8]
        kept = nms_boxes(boxes, scores, iou_thresh=0.3)
        self.assertEqual(len(kept), 2)
        self.assertIn(boxes[1], kept)
        self.assertIn(boxes[2], kept)


class TestMergeTiledTextBoxes(unittest.TestCase):
    def test_deduplicates_overlap_and_stitches_seam_split_line(self):
        boxes = [
            [900.0, 100.0, 980.0, 118.0],
            [902.0, 100.0, 978.0, 118.0],
            [970.0, 101.0, 1150.0, 118.0],
            [900.0, 140.0, 1100.0, 158.0],
        ]
        merged = merge_tiled_text_boxes(boxes)
        self.assertEqual(len(merged), 2)
        merged.sort(key=lambda b: b[1])
        self.assertEqual(merged[0], [900.0, 100.0, 1150.0, 118.0])
        self.assertEqual(merged[1], [900.0, 140.0, 1100.0, 158.0])


class TestNativeResolutionInput(unittest.TestCase):
    def test_icon_detect_pads_1920x1080_without_downscaling(self):
        engine = object.__new__(VisionEngine)
        engine.max_tile_side = 1920
        engine.tile_overlap = 192
        engine.icon_input_name = "images"
        seen_shapes = []

        def fake_run(_outputs, feed):
            arr = feed["images"]
            seen_shapes.append(arr.shape)
            # Return one prediction at cx=100, cy=50, w=40, h=20, conf=0.9
            preds = np.zeros((1, 5, 1), dtype=np.float32)
            preds[0, :, 0] = [100.0, 50.0, 40.0, 20.0, 0.9]
            return [preds]

        engine.icon_sess = MagicMock()
        engine.icon_sess.run.side_effect = fake_run

        img = np.zeros((1080, 1920, 3), dtype=np.uint8)
        boxes = engine.detect_icons(img)
        # 1920 is divisible by 32; 1080 pads up to 1088 (no downscaling!)
        self.assertEqual(seen_shapes, [(1, 3, 1088, 1920)])
        self.assertEqual(boxes, [[80.0, 40.0, 120.0, 60.0]])

    def test_icon_detect_tiles_above_max_tile_side_without_downscaling(self):
        engine = object.__new__(VisionEngine)
        engine.max_tile_side = 1920
        engine.tile_overlap = 192
        engine.icon_input_name = "images"
        seen_shapes = []

        def fake_run(_outputs, feed):
            arr = feed["images"]
            seen_shapes.append(arr.shape)
            preds = np.zeros((1, 5, 1), dtype=np.float32)
            preds[0, :, 0] = [50.0, 50.0, 30.0, 20.0, 0.8]
            return [preds]

        engine.icon_sess = MagicMock()
        engine.icon_sess.run.side_effect = fake_run

        img = np.zeros((1440, 2560, 3), dtype=np.uint8)
        boxes = engine.detect_icons(img)
        # Two 1920x1440 tiles side-by-side (0..1920 and 640..2560), both native 1:1
        self.assertEqual(seen_shapes, [(1, 3, 1440, 1920), (1, 3, 1440, 1920)])
        self.assertEqual(len(boxes), 2)
        self.assertIn([35.0, 40.0, 65.0, 60.0], boxes)
        self.assertIn([675.0, 40.0, 705.0, 60.0], boxes)


if __name__ == "__main__":
    unittest.main()
