"""Latency benchmark for mik.widget-hints CV/OCR pipeline."""
import argparse
import os
import time
import cv2

from daemon.capture import list_monitors, start_parallel_captures
from daemon.detectors import VisionEngine


def _bench_image(engine, label, img, cap_ms):
    t0 = time.perf_counter()
    el_boxes, el_timing = engine.detect_elements(img)
    el_ms = (time.perf_counter() - t0) * 1000.0
    print(
        f"  [{label} elements] {len(el_boxes)} boxes in {el_ms:.1f} ms "
        f"(w/ capture: {cap_ms + el_ms:.1f} ms)  breakdown={el_timing}"
    )

    t0 = time.perf_counter()
    lines, words, w_timing = engine.detect_words(img)
    w_ms = (time.perf_counter() - t0) * 1000.0
    print(
        f"  [{label} words]    {len(words)} words across {len(lines)} lines in {w_ms:.1f} ms "
        f"(w/ capture: {cap_ms + w_ms:.1f} ms)  breakdown={w_timing}"
    )

    sample_ids = [ln["id"] for ln in lines[:6]]
    if sample_ids:
        t0 = time.perf_counter()
        rec = engine.recognize_lines(img, lines, words, sample_ids)
        rec_ms = (time.perf_counter() - t0) * 1000.0
        print(f"  [{label} lazy rec] {len(sample_ids)} lines in {rec_ms:.1f} ms")
        for lid in sample_ids[:3]:
            data = rec.get(lid, {})
            print(f"    line {lid}: {data.get('text', '')!r} -> {list(data.get('words', {}).values())}")
    return el_ms, w_ms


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
    parser.add_argument("image", nargs="?", help="Optional image path (otherwise captures all active monitors)")
    args = parser.parse_args()

    t0 = time.perf_counter()
    engine = VisionEngine(args.models_dir)
    print(f"Models loaded + warmed up in {(time.perf_counter() - t0) * 1000:.0f} ms")
    print("Providers:", engine.providers_info())

    if args.image:
        img = cv2.imread(args.image)
        if img is None:
            raise SystemExit(f"Could not read image: {args.image}")
        print(f"Input image: {args.image} ({img.shape[1]}x{img.shape[0]})")
        _bench_image(engine, "image", img, 0.0)
        return

    monitors = list_monitors()
    t_cap0 = time.perf_counter()
    pool, futures = start_parallel_captures(monitors)
    total_el = 0.0
    total_w = 0.0
    try:
        for idx, (mon, fut) in enumerate(futures):
            img, info, cap_ms = fut.result()
            m = info["monitor"]
            tag = f"{m['name']}{'*' if m['focused'] else ''}"
            print(
                f"Captured monitor {idx + 1}/{len(futures)} '{tag}' "
                f"logical={m['w']:.0f}x{m['h']:.0f} physical={img.shape[1]}x{img.shape[0]} "
                f"scale={m['scale']} in {cap_ms:.1f} ms (wall {(time.perf_counter() - t_cap0) * 1000:.1f} ms)"
            )
            el_ms, w_ms = _bench_image(engine, tag, img, cap_ms)
            total_el += el_ms
            total_w += w_ms
    finally:
        pool.shutdown(wait=False)

    print(f"Total detection across {len(futures)} monitor(s): elements={total_el:.1f} ms, words={total_w:.1f} ms")


if __name__ == "__main__":
    main()
