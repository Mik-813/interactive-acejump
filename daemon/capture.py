"""Active window geometry & fast PPM screenshot capture on Hyprland."""
import json
import subprocess
import time
import cv2
import numpy as np


def _hyprctl_json(cmd):
    out = subprocess.run(
        ["hyprctl", cmd, "-j"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return json.loads(out)


def get_active_window_info():
    """Return active window geometry and its monitor info in Hyprland logical coords."""
    win = _hyprctl_json("activewindow")
    if not win or not win.get("size") or win["size"][0] <= 0 or win["size"][1] <= 0:
        raise RuntimeError("No active window")

    wx, wy = int(win["at"][0]), int(win["at"][1])
    ww, wh = int(win["size"][0]), int(win["size"][1])

    mons = _hyprctl_json("monitors")
    mon = None
    win_mon_id = win.get("monitor")
    for m in mons:
        if m.get("id") == win_mon_id:
            mon = m
            break
    if mon is None:
        # Fallback: monitor containing window center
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

    # Clamp window rect to its monitor so grim -g never fails on offscreen edges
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
    proc = subprocess.run(
        ["grim", "-t", "ppm", "-g", geom, "-"],
        capture_output=True,
        check=True,
    )
    arr = np.frombuffer(proc.stdout, dtype=np.uint8)
    img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if img is None:
        raise RuntimeError("Failed to decode grim PPM output")
    ih, iw = img.shape[:2]
    info["image_size"] = {"w": iw, "h": ih}
    info["scale_x"] = w["w"] / iw
    info["scale_y"] = w["h"] / ih
    capture_ms = (time.perf_counter() - t0) * 1000.0
    return img, info, capture_ms
