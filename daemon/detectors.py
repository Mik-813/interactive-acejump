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


def _icon_providers():
    """Providers for icon_detect. The default exhaustive cuDNN search uses more time and memory."""
    return [
        (p, {"cudnn_conv_algo_search": "HEURISTIC"}) if p == "CUDAExecutionProvider" else p
        for p in _select_providers()
    ]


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
# Input pixel budgets for icon_detect. 1920x1080 fits the GPU budget at 1280 px wide;
# the CPU budget trades some recall for latency.
ICON_MAX_PIXELS_GPU = 950_000
ICON_MAX_PIXELS_CPU = 400_000


class VisionEngine:
    """Holds warm ONNX sessions for UI element detection and PP-OCRv5 mobile det/rec."""

    def __init__(self, models_dir, icon_long_edge=1280, det_limit_side=960):
        self.models_dir = models_dir
        self.icon_long_edge = icon_long_edge
        self.det_limit_side = det_limit_side

        icon_path = os.path.join(models_dir, ICON_MODEL_FILE)
        if not os.path.isfile(icon_path):
            raise FileNotFoundError(f"Missing model: {icon_path}. Run ./run.sh setup")

        sess_opts = ort.SessionOptions()
        sess_opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        self.icon_sess = ort.InferenceSession(icon_path, sess_options=sess_opts, providers=_icon_providers())
        self.icon_input_name = self.icon_sess.get_inputs()[0].name

        use_cuda = "CUDAExecutionProvider" in self.icon_sess.get_providers()
        self.icon_max_pixels = ICON_MAX_PIXELS_GPU if use_cuda else ICON_MAX_PIXELS_CPU
        self.ocr = RapidOCR(
            params={
                "EngineConfig.onnxruntime.use_cuda": use_cuda,
                "Det.ocr_version": OCRVersion.PPOCRV5,
                "Det.model_type": ModelType.MOBILE,
                "Det.limit_type": "max",
                "Det.limit_side_len": det_limit_side,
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

    def detect_icons(self, img_bgr, conf=0.02, iou=0.3):
        """Run OmniParser v2 icon_detect ONNX. Returns list of [x0, y0, x1, y1] in pixels."""
        ih, iw = img_bgr.shape[:2]
        scale = min(self.icon_long_edge / max(ih, iw), (self.icon_max_pixels / (ih * iw)) ** 0.5)
        nw = max(32, int(round(iw * scale / 32.0)) * 32)
        nh = max(32, int(round(ih * scale / 32.0)) * 32)
        resized = cv2.resize(img_bgr, (nw, nh), interpolation=cv2.INTER_AREA)
        inp = resized[:, :, ::-1].transpose(2, 0, 1)[None].astype(np.float32) * (1.0 / 255.0)
        inp = np.ascontiguousarray(inp)

        out = self.icon_sess.run(None, {self.icon_input_name: inp})[0]
        preds = out[0].T  # (N, 5): cx, cy, w, h, conf
        scores = preds[:, 4]
        keep_mask = scores > conf
        if not np.any(keep_mask):
            return []

        preds = preds[keep_mask]
        scores = scores[keep_mask]
        xywh = np.stack(
            [preds[:, 0] - preds[:, 2] * 0.5, preds[:, 1] - preds[:, 3] * 0.5, preds[:, 2], preds[:, 3]],
            axis=1,
        )
        idxs = cv2.dnn.NMSBoxes(xywh.tolist(), scores.tolist(), conf, iou)
        if len(idxs) == 0:
            return []
        idxs = np.array(idxs).reshape(-1)
        xywh = xywh[idxs]

        sx = iw / nw
        sy = ih / nh
        img_area = float(iw * ih)
        boxes = []
        for x, y, w, h in xywh:
            x0 = max(0.0, float(x * sx))
            y0 = max(0.0, float(y * sy))
            x1 = min(float(iw), float((x + w) * sx))
            y1 = min(float(ih), float((y + h) * sy))
            bw, bh = x1 - x0, y1 - y0
            if bw < 6.0 or bh < 6.0:
                continue
            if (bw * bh) / img_area > 0.80:
                continue
            boxes.append([x0, y0, x1, y1])
        return boxes

    def detect_text_lines(self, img_bgr):
        """Run PP-OCRv5 mobile DB text detector. Returns axis-aligned [x0, y0, x1, y1] boxes."""
        res = self.ocr(img_bgr, use_det=True, use_cls=False, use_rec=False)
        if res is None or res.boxes is None or len(res.boxes) == 0:
            return []
        ih, iw = img_bgr.shape[:2]
        boxes = []
        for quad in res.boxes:
            xs = quad[:, 0]
            ys = quad[:, 1]
            x0 = max(0.0, float(xs.min()))
            y0 = max(0.0, float(ys.min()))
            x1 = min(float(iw), float(xs.max()))
            y1 = min(float(ih), float(ys.max()))
            if (x1 - x0) >= 3.0 and (y1 - y0) >= 4.0:
                boxes.append([x0, y0, x1, y1])
        return boxes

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
