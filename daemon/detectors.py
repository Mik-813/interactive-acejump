"""Warm CV & OCR detectors: OmniParser v2 icon_detect + RapidOCR PP-OCRv5 mobile."""
import os
import time
import cv2
import numpy as np
import onnxruntime as ort

try:
    ort.preload_dlls()
except Exception:
    pass

from rapidocr import ModelType, OCRVersion, RapidOCR
from rapidocr.ch_ppocr_rec.typings import TextRecInput


def _select_providers():
    avail = ort.get_available_providers()
    if "CUDAExecutionProvider" in avail:
        return ["CUDAExecutionProvider", "CPUExecutionProvider"]
    return ["CPUExecutionProvider"]


def _cuda_ep_options():
    """CUDA EP options: heuristic cuDNN search + exact-size arena save ~500 MiB VRAM at 1080p."""
    return {
        "cudnn_conv_algo_search": "HEURISTIC",
        "arena_extend_strategy": "kSameAsRequested",
    }


def _icon_providers():
    """Providers for icon_detect."""
    return [
        (p, _cuda_ep_options()) if p == "CUDAExecutionProvider" else p
        for p in _select_providers()
    ]


def compute_tiles(iw, ih, tile_size=1920, overlap=192):
    """Return list of (x0, y0, x1, y1) native-pixel tiles covering iw x ih with overlap.

    When iw <= tile_size and ih <= tile_size, returns a single full-frame tile [(0, 0, iw, ih)].
    """
    if iw <= 0 or ih <= 0:
        return []
    tile_size = max(64, int(tile_size))
    overlap = max(0, min(int(overlap), tile_size - 32))

    def _axis_spans(length):
        if length <= tile_size:
            return [(0, length)]
        step = tile_size - overlap
        spans = []
        pos = 0
        while True:
            end = min(length, pos + tile_size)
            start = max(0, end - tile_size)
            spans.append((start, end))
            if end >= length:
                break
            pos += step
        return spans

    xs = _axis_spans(iw)
    ys = _axis_spans(ih)
    return [(x0, y0, x1, y1) for y0, y1 in ys for x0, x1 in xs]


def nms_boxes(boxes, scores, iou_thresh=0.3):
    """Apply NMS to [x0, y0, x1, y1] boxes with matching confidence scores."""
    if not boxes:
        return []
    xywh = [[b[0], b[1], b[2] - b[0], b[3] - b[1]] for b in boxes]
    idxs = cv2.dnn.NMSBoxes(xywh, [float(s) for s in scores], 0.0, iou_thresh)
    if len(idxs) == 0:
        return []
    idxs = np.array(idxs).reshape(-1)
    return [boxes[int(i)] for i in idxs]


def merge_tiled_text_boxes(boxes, iou_thresh=0.35, contain_thresh=0.75, seam_gap=4.0):
    """Deduplicate overlapping tile text boxes and stitch lines split across a tile seam."""
    if not boxes:
        return []
    ordered = sorted(boxes, key=lambda b: (b[2] - b[0]) * (b[3] - b[1]), reverse=True)
    kept = []
    for b in ordered:
        dup = False
        for k in kept:
            if _box_iou(b, k) > iou_thresh or _containment(b, k) > contain_thresh:
                dup = True
                break
        if not dup:
            kept.append([float(b[0]), float(b[1]), float(b[2]), float(b[3])])

    changed = True
    while changed:
        changed = False
        kept.sort(key=lambda b: (b[1], b[0]))
        out = []
        used = [False] * len(kept)
        for i in range(len(kept)):
            if used[i]:
                continue
            cur = kept[i]
            for j in range(i + 1, len(kept)):
                if used[j]:
                    continue
                other = kept[j]
                h1 = cur[3] - cur[1]
                h2 = other[3] - other[1]
                min_h = min(h1, h2)
                if min_h <= 0.0:
                    continue
                y_ov = min(cur[3], other[3]) - max(cur[1], other[1])
                if y_ov > 0.6 * min_h and max(h1, h2) <= 1.6 * min_h:
                    x_ov = min(cur[2], other[2]) - max(cur[0], other[0])
                    if x_ov >= -seam_gap:
                        cur = [
                            min(cur[0], other[0]),
                            min(cur[1], other[1]),
                            max(cur[2], other[2]),
                            max(cur[3], other[3]),
                        ]
                        used[j] = True
                        changed = True
            out.append(cur)
        kept = out
    return kept


def _box_iou(a, b):
    """IoU between [x0, y0, x1, y1] boxes."""
    ix0 = max(a[0], b[0])
    iy0 = max(a[1], b[1])
    ix1 = min(a[2], b[2])
    iy1 = min(a[3], b[3])
    iw = max(0.0, ix1 - ix0)
    ih = max(0.0, iy1 - iy0)
    inter = iw * ih
    if inter <= 0.0:
        return 0.0
    area_a = max(0.0, (a[2] - a[0]) * (a[3] - a[1]))
    area_b = max(0.0, (b[2] - b[0]) * (b[3] - b[1]))
    denom = area_a + area_b - inter
    return inter / denom if denom > 0.0 else 0.0


def _containment(inner, outer):
    """Fraction of `inner` area covered by `outer`."""
    ix0 = max(inner[0], outer[0])
    iy0 = max(inner[1], outer[1])
    ix1 = min(inner[2], outer[2])
    iy1 = min(inner[3], outer[3])
    inter = max(0.0, ix1 - ix0) * max(0.0, iy1 - iy0)
    area = max(1e-6, (inner[2] - inner[0]) * (inner[3] - inner[1]))
    return inter / area


def _sort_reading_order(boxes):
    """Sort [x0, y0, x1, y1] boxes into natural reading order (rows top-down, left-to-right)."""
    if not boxes:
        return []
    indexed = list(enumerate(boxes))
    # Sort by vertical center first
    indexed.sort(key=lambda item: (item[1][1] + item[1][3]) * 0.5)

    rows = []
    for item in indexed:
        _, b = item
        by0, by1 = b[1], b[3]
        bh = max(1.0, by1 - by0)
        placed = False
        for row in reversed(rows):
            ry0, ry1 = row["y0"], row["y1"]
            rh = max(1.0, ry1 - ry0)
            overlap = min(by1, ry1) - max(by0, ry0)
            if overlap > 0.45 * min(bh, rh):
                row["items"].append(item)
                row["y0"] = min(ry0, by0)
                row["y1"] = max(ry1, by1)
                placed = True
                break
            if by0 > ry1 + bh:
                break
        if not placed:
            rows.append({"y0": by0, "y1": by1, "items": [item]})

    rows.sort(key=lambda r: r["y0"])
    ordered = []
    for row in rows:
        row["items"].sort(key=lambda item: item[1][0])
        ordered.extend(item[0] for item in row["items"])
    return ordered


def split_line_into_words(img_bgr, box):
    """Split a line box [x0, y0, x1, y1] into word boxes via vertical ink projection."""
    ih, iw = img_bgr.shape[:2]
    x0 = max(0, int(np.floor(box[0])))
    y0 = max(0, int(np.floor(box[1])))
    x1 = min(iw, int(np.ceil(box[2])))
    y1 = min(ih, int(np.ceil(box[3])))
    w = x1 - x0
    h = y1 - y0
    if w <= 4 or h <= 3:
        return [[x0, y0, x1, y1]]

    crop = img_bgr[y0:y1, x0:x1]
    gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)

    # Estimate background luminance from the 1px border of the crop
    border = np.concatenate([gray[0, :], gray[-1, :], gray[:, 0], gray[:, -1]])
    bg = float(np.median(border))
    diff = np.abs(gray.astype(np.float32) - bg).astype(np.uint8)

    if int(diff.max()) < 18:
        return [[x0, y0, x1, y1]]

    # Otsu threshold on contrast against local background, floored to reject compression noise
    otsu_val, _ = cv2.threshold(diff, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    thresh = max(18.0, min(float(otsu_val), 90.0))
    mask = diff >= thresh

    # Ignore top/bottom 1px border noise if height allows
    if h >= 8:
        col_ink = mask[1:-1, :].any(axis=0)
    else:
        col_ink = mask.any(axis=0)

    if not col_ink.any():
        return [[x0, y0, x1, y1]]

    # Dynamic inter-word gap threshold proportional to line height
    gap_thresh = max(2, min(12, int(round(h * 0.17))))

    # Find contiguous ink runs
    padded = np.concatenate(([False], col_ink, [False]))
    starts = np.flatnonzero(~padded[:-1] & padded[1:])
    ends = np.flatnonzero(padded[:-1] & ~padded[1:])

    # Merge runs separated by gaps smaller than gap_thresh
    merged = []
    for s, e in zip(starts.tolist(), ends.tolist()):
        if merged and (s - merged[-1][1]) < gap_thresh:
            merged[-1][1] = e
        else:
            merged.append([s, e])

    # Drop 1px noise specks if other segments exist
    if len(merged) > 1:
        filtered = [m for m in merged if (m[1] - m[0]) >= 2]
        if filtered:
            merged = filtered

    words = []
    for s, e in merged:
        wx0 = max(x0, x0 + s - 1)
        wx1 = min(x1, x0 + e + 1)
        if wx1 > wx0:
            words.append([wx0, y0, wx1, y1])

    return words if words else [[x0, y0, x1, y1]]


def _is_cjk(ch):
    code = ord(ch)
    return (
        0x4E00 <= code <= 0x9FFF
        or 0x3400 <= code <= 0x4DBF
        or 0x3040 <= code <= 0x30FF
        or 0xAC00 <= code <= 0xD7AF
    )


def _join_tokens(tokens):
    if not tokens:
        return ""
    out = tokens[0]
    for tok in tokens[1:]:
        if not tok:
            continue
        if out and _is_cjk(out[-1]) and _is_cjk(tok[0]):
            out += tok
        else:
            out += " " + tok
    return out


ICON_MODEL_FILE = "icon_detect_v2.onnx"
# Native single-pass ceiling; monitors up to 1920px (e.g. 1920x1080) run in one
# unscaled 1:1 pass, while larger monitors (1440p/4K) run overlapping native tiles.
DEFAULT_MAX_TILE_SIDE = 1920
DEFAULT_TILE_OVERLAP = 192


class VisionEngine:
    """Holds warm ONNX sessions for UI element detection and PP-OCRv5 mobile det/rec."""

    def __init__(self, models_dir, max_tile_side=DEFAULT_MAX_TILE_SIDE, tile_overlap=DEFAULT_TILE_OVERLAP):
        self.models_dir = models_dir
        self.max_tile_side = int(max_tile_side)
        self.tile_overlap = int(tile_overlap)

        icon_path = os.path.join(models_dir, ICON_MODEL_FILE)
        if not os.path.isfile(icon_path):
            raise FileNotFoundError(f"Missing model: {icon_path}. Run ./run.sh setup")

        sess_opts = ort.SessionOptions()
        sess_opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        self.icon_sess = ort.InferenceSession(icon_path, sess_options=sess_opts, providers=_icon_providers())
        self.icon_input_name = self.icon_sess.get_inputs()[0].name

        use_cuda = "CUDAExecutionProvider" in self.icon_sess.get_providers()
        cuda_opts = _cuda_ep_options()
        self.ocr = RapidOCR(
            params={
                "EngineConfig.onnxruntime.use_cuda": use_cuda,
                "EngineConfig.onnxruntime.cuda_ep_cfg.cudnn_conv_algo_search": cuda_opts["cudnn_conv_algo_search"],
                "EngineConfig.onnxruntime.cuda_ep_cfg.arena_extend_strategy": cuda_opts["arena_extend_strategy"],
                "Global.max_side_len": max(4096, self.max_tile_side),
                "Det.ocr_version": OCRVersion.PPOCRV5,
                "Det.model_type": ModelType.MOBILE,
                "Det.limit_type": "max",
                "Det.limit_side_len": self.max_tile_side,
                "Rec.ocr_version": OCRVersion.PPOCRV5,
                "Rec.model_type": ModelType.MOBILE,
                "Rec.rec_batch_num": 6,
                "Global.use_cls": False,
            }
        )
        self._warmup()

    def _warmup(self):
        dummy = np.full((320, 640, 3), 240, dtype=np.uint8)
        cv2.putText(dummy, "Hello World", (20, 80), cv2.FONT_HERSHEY_SIMPLEX, 1.0, (20, 20, 20), 2)
        self.detect_icons(dummy)
        self.detect_text_lines(dummy)
        self.ocr(dummy[40:100, 10:250], use_det=False, use_cls=False, use_rec=True)

    def providers_info(self):
        return {
            "icon_detect": self.icon_sess.get_providers(),
            "text_det": self.ocr.text_det.session.session.get_providers()
            if self.ocr.text_det and self.ocr.text_det.session
            else [],
            "text_rec": self.ocr.text_rec.session.session.get_providers()
            if self.ocr.text_rec and self.ocr.text_rec.session
            else [],
        }

    def _detect_icons_tile(self, crop_bgr, x0_off, y0_off, img_area, conf, iou):
        """Run icon_detect at native 1:1 resolution on one tile (right/bottom padded to /32)."""
        ch, cw = crop_bgr.shape[:2]
        pw = ((cw + 31) // 32) * 32
        ph = ((ch + 31) // 32) * 32
        inp = np.zeros((1, 3, ph, pw), dtype=np.float32)
        inp[0, :, :ch, :cw] = crop_bgr[:, :, ::-1].transpose(2, 0, 1).astype(np.float32) * (1.0 / 255.0)

        out = self.icon_sess.run(None, {self.icon_input_name: inp})[0]
        preds = out[0].T  # (N, 5): cx, cy, w, h, conf
        scores = preds[:, 4]
        keep_mask = scores > conf
        if not np.any(keep_mask):
            return [], []

        preds = preds[keep_mask]
        scores = scores[keep_mask]
        xywh = np.stack(
            [preds[:, 0] - preds[:, 2] * 0.5, preds[:, 1] - preds[:, 3] * 0.5, preds[:, 2], preds[:, 3]],
            axis=1,
        )
        idxs = cv2.dnn.NMSBoxes(xywh.tolist(), scores.tolist(), conf, iou)
        if len(idxs) == 0:
            return [], []
        idxs = np.array(idxs).reshape(-1)

        boxes = []
        kept_scores = []
        for idx in idxs:
            x, y, w, h = xywh[idx]
            bx0 = max(0.0, float(x)) + x0_off
            by0 = max(0.0, float(y)) + y0_off
            bx1 = min(float(cw), float(x + w)) + x0_off
            by1 = min(float(ch), float(y + h)) + y0_off
            bw, bh = bx1 - bx0, by1 - by0
            if bw < 6.0 or bh < 6.0:
                continue
            if (bw * bh) / img_area > 0.80:
                continue
            boxes.append([bx0, by0, bx1, by1])
            kept_scores.append(float(scores[idx]))
        return boxes, kept_scores

    def detect_icons(self, img_bgr, conf=0.02, iou=0.3):
        """Run OmniParser v2 icon_detect ONNX at native resolution. Returns [x0, y0, x1, y1] boxes."""
        ih, iw = img_bgr.shape[:2]
        if ih <= 0 or iw <= 0:
            return []
        img_area = float(iw * ih)
        tiles = compute_tiles(iw, ih, self.max_tile_side, self.tile_overlap)
        if len(tiles) == 1:
            boxes, _ = self._detect_icons_tile(img_bgr, 0, 0, img_area, conf, iou)
            return boxes

        all_boxes = []
        all_scores = []
        for tx0, ty0, tx1, ty1 in tiles:
            crop = img_bgr[ty0:ty1, tx0:tx1]
            t_boxes, t_scores = self._detect_icons_tile(crop, tx0, ty0, img_area, conf, iou)
            all_boxes.extend(t_boxes)
            all_scores.extend(t_scores)
        return nms_boxes(all_boxes, all_scores, iou_thresh=iou)

    def _detect_text_tile(self, crop_bgr, x0_off, y0_off):
        res = self.ocr(crop_bgr, use_det=True, use_cls=False, use_rec=False)
        if res is None or res.boxes is None or len(res.boxes) == 0:
            return []
        ch, cw = crop_bgr.shape[:2]
        boxes = []
        for quad in res.boxes:
            xs = quad[:, 0]
            ys = quad[:, 1]
            x0 = max(0.0, float(xs.min())) + x0_off
            y0 = max(0.0, float(ys.min())) + y0_off
            x1 = min(float(cw), float(xs.max())) + x0_off
            y1 = min(float(ch), float(ys.max())) + y0_off
            if (x1 - x0) >= 3.0 and (y1 - y0) >= 4.0:
                boxes.append([x0, y0, x1, y1])
        return boxes

    def detect_text_lines(self, img_bgr):
        """Run PP-OCRv5 mobile DB text detector at native resolution. Returns [x0, y0, x1, y1] boxes."""
        ih, iw = img_bgr.shape[:2]
        if ih <= 0 or iw <= 0:
            return []
        tiles = compute_tiles(iw, ih, self.max_tile_side, self.tile_overlap)
        if len(tiles) == 1:
            return self._detect_text_tile(img_bgr, 0, 0)

        raw_boxes = []
        for tx0, ty0, tx1, ty1 in tiles:
            crop = img_bgr[ty0:ty1, tx0:tx1]
            raw_boxes.extend(self._detect_text_tile(crop, tx0, ty0))
        return merge_tiled_text_boxes(raw_boxes)

    def detect_elements(self, img_bgr):
        """Detect clickable UI elements: OmniParser icon_detect + text-line boxes, deduped."""
        t0 = time.perf_counter()
        icon_boxes = self.detect_icons(img_bgr)
        t1 = time.perf_counter()
        text_boxes = self.detect_text_lines(img_bgr)
        t2 = time.perf_counter()

        ih, iw = img_bgr.shape[:2]
        img_area = float(iw * ih)

        # Keep icon boxes (skip huge container panels > 35% of window)
        merged = [b for b in icon_boxes if ((b[2] - b[0]) * (b[3] - b[1])) / img_area <= 0.35]

        # Union with text boxes that aren't already represented by a small/medium icon box
        for tb in text_boxes:
            tb_area = (tb[2] - tb[0]) * (tb[3] - tb[1])
            duplicate = False
            for ib in merged:
                if _box_iou(tb, ib) > 0.50:
                    duplicate = True
                    break
                ib_area = (ib[2] - ib[0]) * (ib[3] - ib[1])
                if ib_area <= tb_area * 4.5 and _containment(tb, ib) > 0.75:
                    duplicate = True
                    break
            if not duplicate:
                merged.append(tb)

        order = _sort_reading_order(merged)
        ordered = [merged[i] for i in order]
        timing = {
            "icon_det_ms": round((t1 - t0) * 1000.0, 1),
            "text_det_ms": round((t2 - t1) * 1000.0, 1),
            "merge_ms": round((time.perf_counter() - t2) * 1000.0, 1),
        }
        return ordered, timing

    def detect_words(self, img_bgr):
        """Detect text lines and split into word boxes without running recognition."""
        t0 = time.perf_counter()
        raw_lines = self.detect_text_lines(img_bgr)
        t1 = time.perf_counter()

        order = _sort_reading_order(raw_lines)
        sorted_lines = [raw_lines[i] for i in order]

        lines = []
        words = []
        for lid, lbox in enumerate(sorted_lines):
            wboxes = split_line_into_words(img_bgr, lbox)
            word_ids = []
            for wbox in wboxes:
                wid = len(words)
                word_ids.append(wid)
                words.append({"id": wid, "line_id": lid, "px_rect": wbox})
            lines.append({"id": lid, "px_rect": lbox, "word_ids": word_ids})

        t2 = time.perf_counter()
        timing = {
            "text_det_ms": round((t1 - t0) * 1000.0, 1),
            "word_split_ms": round((t2 - t1) * 1000.0, 1),
        }
        return lines, words, timing

    def recognize_lines(self, img_bgr, lines, words, line_ids):
        """Run PP-OCRv5 mobile recognition on the requested line_ids and map text to word boxes."""
        if not line_ids:
            return {}

        ih, iw = img_bgr.shape[:2]
        crops = []
        crop_meta = []  # (line_id, crop_x0, crop_w)
        for lid in line_ids:
            if lid < 0 or lid >= len(lines):
                continue
            x0, y0, x1, y1 = lines[lid]["px_rect"]
            cx0 = max(0, int(np.floor(x0)) - 2)
            cy0 = max(0, int(np.floor(y0)) - 2)
            cx1 = min(iw, int(np.ceil(x1)) + 2)
            cy1 = min(ih, int(np.ceil(y1)) + 2)
            if cx1 <= cx0 or cy1 <= cy0:
                continue
            crops.append(img_bgr[cy0:cy1, cx0:cx1])
            crop_meta.append((lid, cx0, cx1 - cx0))

        if not crops:
            return {}

        rec_res = self.ocr.text_rec(TextRecInput(img=crops, return_word_box=True))
        txts = rec_res.txts or ()
        word_results = rec_res.word_results or ()

        out = {}
        for idx, (lid, crop_x0, crop_w) in enumerate(crop_meta):
            full_txt = txts[idx].strip() if idx < len(txts) and txts[idx] else ""
            wids = lines[lid]["word_ids"]
            word_texts = {wid: "" for wid in wids}

            if not full_txt or not wids:
                out[lid] = {"text": full_txt, "words": word_texts}
                continue

            if len(wids) == 1:
                word_texts[wids[0]] = full_txt
                out[lid] = {"text": full_txt, "words": word_texts}
                continue

            winfo = word_results[idx] if idx < len(word_results) else None
            mapped = False
            if winfo is not None and getattr(winfo, "words", None) and getattr(winfo, "line_txt_len", 0):
                line_len = float(winfo.line_txt_len)
                buckets = {wid: [] for wid in wids}
                w_rects = [(wid, words[wid]["px_rect"][0], words[wid]["px_rect"][2]) for wid in wids]

                for tok_chars, cols in zip(winfo.words, winfo.word_cols):
                    tok = "".join(tok_chars).strip()
                    if not tok or not cols:
                        continue
                    tx0 = crop_x0 + (min(cols) / line_len) * crop_w
                    tx1 = crop_x0 + ((max(cols) + 1.0) / line_len) * crop_w
                    tcx = 0.5 * (tx0 + tx1)

                    best_wid = None
                    best_overlap = 0.0
                    for wid, wx0, wx1 in w_rects:
                        ov = min(tx1, wx1) - max(tx0, wx0)
                        if ov > best_overlap:
                            best_overlap = ov
                            best_wid = wid
                    if best_wid is None:
                        best_wid = min(w_rects, key=lambda r: abs(tcx - 0.5 * (r[1] + r[2])))[0]
                    buckets[best_wid].append(tok)

                if any(buckets.values()):
                    for wid in wids:
                        word_texts[wid] = _join_tokens(buckets[wid])
                    mapped = True

            if not mapped:
                parts = full_txt.split()
                if len(parts) == len(wids):
                    for wid, part in zip(wids, parts):
                        word_texts[wid] = part
                elif parts:
                    # Distribute tokens across word boxes proportionally
                    for i, part in enumerate(parts):
                        slot = min(len(wids) - 1, int(i * len(wids) / len(parts)))
                        wid = wids[slot]
                        word_texts[wid] = (word_texts[wid] + " " + part).strip()

            out[lid] = {"text": full_txt, "words": word_texts}

        return out
