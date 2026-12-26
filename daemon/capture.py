"""Multi-monitor geometry & fast native-resolution PPM capture on Hyprland (and Sway)."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
import subprocess
import time
import cv2
import numpy as np

from daemon.proc import run_bounded

CAPTURE_TIMEOUT_S = 5.0


def _hyprctl_json(cmd):
    out = subprocess.run(
        ["hyprctl", cmd, "-j"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return json.loads(out)


def _swaymsg_json(cmd):
    out = subprocess.run(
        ["swaymsg", "-t", cmd, "-r"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return json.loads(out)


def _normalize_hypr_monitors(raw_mons):
    """Normalize `hyprctl monitors -j` entries into monitor info dicts."""
    result = []
    for m in raw_mons:
        if m.get("disabled"):
            continue
        scale = float(m.get("scale") or 1.0)
        phys_w = int(m["width"])
        phys_h = int(m["height"])
        transform = int(m.get("transform", 0) or 0)
        if transform % 2:
            phys_w, phys_h = phys_h, phys_w
        mw = phys_w / scale
        mh = phys_h / scale
        result.append({
            "name": str(m["name"]),
            "x": float(m["x"]),
            "y": float(m["y"]),
            "w": mw,
            "h": mh,
            "phys_w": phys_w,
            "phys_h": phys_h,
            "scale": scale,
            "transform": transform,
            "focused": bool(m.get("focused")),
        })
    return result


def _normalize_sway_outputs(raw_outputs):
    """Normalize `swaymsg -t get_outputs -r` entries into monitor info dicts."""
    result = []
    for o in raw_outputs:
        if not o.get("active", True):
            continue
        rect = o.get("rect") or {}
        mode = o.get("current_mode") or {}
        scale = float(o.get("scale") or 1.0)
        mw = float(rect.get("width", 0))
        mh = float(rect.get("height", 0))
        if mw <= 0 or mh <= 0:
            continue
        phys_w = int(mode.get("width") or round(mw * scale))
        phys_h = int(mode.get("height") or round(mh * scale))
        transform_str = str(o.get("transform") or "normal")
        rotated = "90" in transform_str or "270" in transform_str
        if rotated and phys_w > phys_h and mw < mh:
            phys_w, phys_h = phys_h, phys_w
        elif rotated and phys_h > phys_w and mh < mw:
            phys_w, phys_h = phys_h, phys_w
        result.append({
            "name": str(o["name"]),
            "x": float(rect.get("x", 0)),
            "y": float(rect.get("y", 0)),
            "w": mw,
            "h": mh,
            "phys_w": phys_w,
            "phys_h": phys_h,
            "scale": scale,
            "transform": 1 if rotated else 0,
            "focused": bool(o.get("focused")),
        })
    return result


def order_monitors(monitors):
    """Return active monitors ordered focused-first, then deterministically by (x, y, name)."""
    return sorted(
        monitors,
        key=lambda m: (0 if m.get("focused") else 1, m["x"], m["y"], m["name"]),
    )


def list_monitors():
    """Return active monitors ordered with the focused monitor first.

    Uses Hyprland when HYPRLAND_INSTANCE_SIGNATURE is set (or SWAYSOCK is unset),
    and falls back to Sway outputs when running inside a Sway session.
    """
    use_sway = bool(os.environ.get("SWAYSOCK")) and not os.environ.get("HYPRLAND_INSTANCE_SIGNATURE")
    if use_sway:
        mons = _normalize_sway_outputs(_swaymsg_json("get_outputs"))
    else:
        mons = _normalize_hypr_monitors(_hyprctl_json("monitors"))
    if not mons:
        raise RuntimeError("No active monitors found")
    return order_monitors(mons)


def build_monitor_capture_info(mon, img_w, img_h):
    """Build capture info dict mapping image pixels to logical coordinates on `mon`."""
    if img_w <= 0 or img_h <= 0:
        raise RuntimeError(f"Invalid captured image size {img_w}x{img_h} for {mon['name']}")
    return {
        "monitor": {
            "name": mon["name"],
            "x": mon["x"],
            "y": mon["y"],
            "w": mon["w"],
            "h": mon["h"],
            "scale": mon["scale"],
            "focused": bool(mon.get("focused")),
        },
        "image_size": {"w": int(img_w), "h": int(img_h)},
        "scale_x": mon["w"] / float(img_w),
        "scale_y": mon["h"] / float(img_h),
    }


def box_to_monitor_coords(box, info):
    """Convert image-pixel [x0, y0, x1, y1] box into monitor-local and global logical coords."""
    mon = info["monitor"]
    sx = info["scale_x"]
    sy = info["scale_y"]
    lx0 = box[0] * sx
    ly0 = box[1] * sy
    lx1 = box[2] * sx
    ly1 = box[3] * sy
    return {
        "x": round(lx0, 2),
        "y": round(ly0, 2),
        "w": round(lx1 - lx0, 2),
        "h": round(ly1 - ly0, 2),
        "cx": round(mon["x"] + (lx0 + lx1) * 0.5, 2),
        "cy": round(mon["y"] + (ly0 + ly1) * 0.5, 2),
    }


def _max_ppm_bytes(phys_w, phys_h):
    """Twice the size of an 8-bit RGB image, which leaves room for scale rounding."""
    return int(phys_w) * int(phys_h) * 3 * 2 + (1 << 20)


def capture_monitor(mon, cancelled=None):
    """Capture a single output at native physical resolution via `grim -o` (uncompressed PPM).

    `cancelled` is polled during the capture; once true, grim is killed.
    """
    t0 = time.perf_counter()
    out = run_bounded(
        ["grim", "-o", mon["name"], "-t", "ppm", "-"],
        CAPTURE_TIMEOUT_S,
        _max_ppm_bytes(mon["phys_w"], mon["phys_h"]),
        cancelled,
    )
    arr = np.frombuffer(out, dtype=np.uint8)
    img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if img is None:
        raise RuntimeError(f"Failed to decode grim PPM output for {mon['name']}")
    ih, iw = img.shape[:2]
    info = build_monitor_capture_info(mon, iw, ih)
    capture_ms = (time.perf_counter() - t0) * 1000.0
    return img, info, capture_ms


def start_parallel_captures(monitors, cancelled=None):
    """Launch `capture_monitor` for all monitors in parallel.

    Returns (executor, [(mon, future), ...]) in the same order as `monitors` so
    the caller can await index 0 (the focused monitor) first while secondary
    captures complete in the background. Caller must shut down the executor.
    Captures still running once `cancelled` returns true are killed.
    """
    workers = max(1, min(len(monitors), 4))
    pool = ThreadPoolExecutor(max_workers=workers)
    futures = [(mon, pool.submit(capture_monitor, mon, cancelled)) for mon in monitors]
    return pool, futures


def get_active_window_info():
    """Return active window geometry and its monitor info in Hyprland logical coords."""
    win = _hyprctl_json("activewindow")
    if not win or not win.get("size") or win["size"][0] <= 0 or win["size"][1] <= 0:
        raise RuntimeError("No active window")

    wx, wy = int(win["at"][0]), int(win["at"][1])
    ww, wh = int(win["size"][0]), int(win["size"][1])

    mons = [m for m in _hyprctl_json("monitors") if not m.get("disabled")]
    mon = None
    win_mon_id = win.get("monitor")
    for m in mons:
        if m.get("id") == win_mon_id:
            mon = m
            break
    if mon is None:
        cx, cy = wx + ww / 2, wy + wh / 2
        for m in mons:
            s = m.get("scale") or 1.0
            mw, mh = m["width"] / s, m["height"] / s
            if m.get("transform", 0) % 2:
                mw, mh = mh, mw
            if m["x"] <= cx < m["x"] + mw and m["y"] <= cy < m["y"] + mh:
                mon = m
                break
    if mon is None and mons:
        mon = mons[0]
    if mon is None:
        raise RuntimeError("No monitors found")

    scale = float(mon.get("scale") or 1.0)
    mw = mon["width"] / scale
    mh = mon["height"] / scale
    if mon.get("transform", 0) % 2:
        mw, mh = mh, mw

    mx, my = int(mon["x"]), int(mon["y"])
    x0 = max(mx, wx)
    y0 = max(my, wy)
    x1 = min(int(round(mx + mw)), wx + ww)
    y1 = min(int(round(my + mh)), wy + wh)
    cw, ch = x1 - x0, y1 - y0
    if cw <= 0 or ch <= 0:
        raise RuntimeError("Active window is offscreen")

    return {
        "window": {"x": x0, "y": y0, "w": cw, "h": ch},
        "monitor": {
            "name": mon["name"],
            "x": mx,
            "y": my,
            "w": int(round(mw)),
            "h": int(round(mh)),
            "scale": scale,
        },
        "title": win.get("title", ""),
        "class": win.get("class", ""),
    }


def capture_active_window():
    """Capture the focused Hyprland window as a BGR numpy array (uncompressed PPM via grim)."""
    t0 = time.perf_counter()
    info = get_active_window_info()
    w = info["window"]
    geom = f"{w['x']},{w['y']} {w['w']}x{w['h']}"
    scale = info["monitor"]["scale"]
    out = run_bounded(
        ["grim", "-t", "ppm", "-g", geom, "-"],
        CAPTURE_TIMEOUT_S,
        _max_ppm_bytes(w["w"] * scale, w["h"] * scale),
    )
    arr = np.frombuffer(out, dtype=np.uint8)
    img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if img is None:
        raise RuntimeError("Failed to decode grim PPM output")
    ih, iw = img.shape[:2]
    info["image_size"] = {"w": iw, "h": ih}
    info["scale_x"] = w["w"] / iw
    info["scale_y"] = w["h"] / ih
    capture_ms = (time.perf_counter() - t0) * 1000.0
    return img, info, capture_ms
