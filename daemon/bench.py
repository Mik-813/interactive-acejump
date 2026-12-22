"""Latency benchmark for mik.widget-hints CV/OCR pipeline."""
import argparse
import os
import time
import cv2

from daemon.capture import capture_active_window
from daemon.detectors import VisionEngine


def main():
    parser = argparse.ArgumentParser(description="Benchmark mik.widget-hints latency")
    parser.add_argument(
        "--models-dir",
        default=os.path.join(
            os.environ.get("MIK_HINTS_HOME")
            or os.path.join(os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share"), "mik.widget-hints"),
            "models",
        ),
    )
    parser.add_argument("image", nargs="?", help="Optional image path (otherwise captures active window)")
    args = parser.parse_args()

    t0 = time.perf_counter()
    engine = VisionEngine(args.models_dir)
    print(f"Models loaded + warmed up in {(time.perf_counter() - t0) * 1000:.0f} ms")
    print("Providers:", engine.providers_info())

    if args.image:
        img = cv2.imread(args.image)
        if img is None:
            raise SystemExit(f"Could not read image: {args.image}")
        cap_ms = 0.0
        print(f"Input image: {args.image} ({img.shape[1]}x{img.shape[0]})")
    else:
        img, info, cap_ms = capture_active_window()
        w = info["window"]
        print(
            f"Captured active window '{info['class']}' "
            f"logical={w['w']}x{w['h']} physical={img.shape[1]}x{img.shape[0]} "
            f"scale={info['monitor']['scale']} in {cap_ms:.1f} ms"
        )

    # Elements
    t0 = time.perf_counter()
    el_boxes, el_timing = engine.detect_elements(img)
    el_ms = (time.perf_counter() - t0) * 1000.0
    print(
        f"[elements] {len(el_boxes)} boxes in {el_ms:.1f} ms "
        f"(total w/ capture: {cap_ms + el_ms:.1f} ms)  breakdown={el_timing}"
    )

    # Words (det + split only)
    t0 = time.perf_counter()
    lines, words, w_timing = engine.detect_words(img)
    w_ms = (time.perf_counter() - t0) * 1000.0
    print(
        f"[words]    {len(words)} words across {len(lines)} lines in {w_ms:.1f} ms "
        f"(total w/ capture: {cap_ms + w_ms:.1f} ms)  breakdown={w_timing}"
    )

    # Lazy OCR on first 6 lines (typical neighbourhood batch)
    sample_ids = [ln["id"] for ln in lines[:6]]
    if sample_ids:
        t0 = time.perf_counter()
        rec = engine.recognize_lines(img, lines, words, sample_ids)
        rec_ms = (time.perf_counter() - t0) * 1000.0
        print(f"[lazy rec] {len(sample_ids)} lines in {rec_ms:.1f} ms")
        for lid in sample_ids[:3]:
            data = rec.get(lid, {})
            print(f"  line {lid}: {data.get('text', '')!r} -> {list(data.get('words', {}).values())}")


if __name__ == "__main__":
    main()
