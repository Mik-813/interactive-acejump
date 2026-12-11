#!/usr/bin/env python3
"""Hint backend for mik.hints.

Usage: hints.py session <elements|words>

Prints one JSON line describing the focused window and its hint targets, then
reads commands from stdin (keeping AT-SPI object references alive):
  activate <id> | focus <id> | select <id> | quit
"""
import json
import os
import re
import subprocess
import sys
import time
import unicodedata

WORD_RE = re.compile(r"[^\s\ufffc\u2028\u2029]+")
MAX_ELEMENTS = 1200
MAX_WORDS = 2500
MAX_NODES = 6000
TIME_BUDGET = 2.5

TERMINAL_CLASSES = {"foot", "footclient"}


INTERACTIVE_ROLES = {
    "push button", "button", "toggle button", "check box", "radio button", "link", "menu item",
    "check menu item", "radio menu item", "combo box", "entry", "password text", "spin button",
    "slider", "page tab", "list item", "tree item", "table cell", "text", "switch", "menu",
    "icon", "terminal", "editbar", "column header", "row header", "image map", "toggle",
}

CLIP_ROLES = {"scroll pane", "viewport", "document web", "document frame", "document text", "terminal"}


def intersect(a, b):
    x1, y1 = max(a[0], b[0]), max(a[1], b[1])
    x2, y2 = min(a[0] + a[2], b[0] + b[2]), min(a[1] + a[3], b[1] + b[3])
    return (x1, y1, max(0, x2 - x1), max(0, y2 - y1))


TEXT_ROLES_SKIP = {"application", "frame", "window", "filler", "panel", "scroll pane", "viewport"}


def out(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def hypr(*args):
    return subprocess.run(["hyprctl", *args], capture_output=True, text=True).stdout


def active_window():
    override = os.environ.get("MIK_HINTS_WINDOW")
    if override:
        try:
            for c in json.loads(hypr("clients", "-j")):
                if c.get("address") == override:
                    return c
        except json.JSONDecodeError:
            pass
    try:
        return json.loads(hypr("activewindow", "-j") or "{}")
    except json.JSONDecodeError:
        return {}


def monitor_for(win):
    try:
        mons = json.loads(hypr("monitors", "-j"))
    except json.JSONDecodeError:
        return None
    for m in mons:
        if m.get("id") == win.get("monitor"):
            return m
    return mons[0] if mons else None


# ---------------------------------------------------------------- terminal --

def foot_config():
    cfg = {"family": "monospace", "size": 9.0, "padX": 2, "padY": 2, "colors": {}}
    paths = [os.path.expanduser("~/.config/foot/foot.ini")]
    seen = set()
    while paths:
        p = os.path.expanduser(paths.pop(0))
        if p in seen or not os.path.exists(p):
            continue
        seen.add(p)
        section = "main"
        for raw in open(p, encoding="utf-8", errors="replace"):
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("["):
                section = line.strip("[]")
                continue
            if "=" not in line:
                continue
            k, v = (s.strip() for s in line.split("=", 1))
            if section == "main" and k == "include":
                paths.append(v)
            elif section == "main" and k == "font":
                first = v.split(",")[0]
                parts = first.split(":")
                cfg["family"] = parts[0]
                for opt in parts[1:]:
                    if opt.startswith("size="):
                        cfg["size"] = float(opt[5:])
            elif section == "main" and k == "pad":
                m = re.match(r"(\d+)x(\d+)", v)
                if m:
                    cfg["padX"], cfg["padY"] = int(m.group(1)), int(m.group(2))
            elif section in ("colors", "colors-dark"):
                cfg["colors"][k] = v
    return cfg


def is_foot(win):
    if win.get("class") in TERMINAL_CLASSES:
        return True
    try:
        return open("/proc/%d/comm" % win["pid"]).read().strip() in TERMINAL_CLASSES
    except Exception:
        return False


def dump_path():
    return os.path.join(os.environ.get("XDG_RUNTIME_DIR", "/tmp"), "mik-hints-term.txt")


def pty_size(pid):
    import fcntl
    import struct
    import termios
    try:
        kids = open("/proc/%d/task/%d/children" % (pid, pid)).read().split()
    except OSError:
        kids = []
    for kid in kids:
        try:
            tty = os.readlink("/proc/%s/fd/0" % kid)
            if not tty.startswith("/dev/pts/"):
                continue
            fd = os.open(tty, os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK)
            try:
                rows, cols, xp, yp = struct.unpack("HHHH", fcntl.ioctl(fd, termios.TIOCGWINSZ, b"\0" * 8))
            finally:
                os.close(fd)
            if rows and cols:
                return rows, cols, xp, yp
        except OSError:
            continue
    return None


def char_width(ch):
    if unicodedata.combining(ch) or ch in "\u200b\u200c\u200d\ufe0f":
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def grid_rows(text, cols, max_rows):
    """Re-wrap foot's logical lines into terminal rows of single-cell strings."""
    rows, wraps = [], []
    for line in text.split("\n"):
        row = []
        for ch in line:
            w = char_width(ch)
            if w == 0:
                if row:
                    row[-1] += ch
                continue
            if len(row) + w > cols:
                rows.append(row)
                wraps.append(True)
                row = []
            row.append(ch)
            if w == 2:
                row.append("")
        rows.append(row)
        wraps.append(False)
    # pipe-visible ends with the cursor row; keep the bottom-most rows.
    return rows[-max_rows:], wraps[-max_rows:]


def terminal_session(win, mode):
    path = dump_path()
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    hypr("dispatch", "hl.dsp.send_shortcut({ mods = 'CTRL SHIFT ALT', key = 'F12', window = 'address:%s' })" % win["address"])
    deadline = time.time() + 1.5
    while time.time() < deadline and not os.path.exists(path):
        time.sleep(0.02)
    time.sleep(0.03)
    if not os.path.exists(path):
        return {"kind": "error", "message": "Terminal did not dump its screen (is the foot pipe-visible binding installed?)"}
    text = open(path, encoding="utf-8", errors="replace").read()
    os.unlink(path)
    cfg = foot_config()
    colors = cfg["colors"]
    size = pty_size(win["pid"])
    if size:
        nrows, cols, xp, yp = size
        cw, ch = xp / cols, yp / nrows
    else:
        cw, ch = 7.0, 14.0
        cols = max(1, int((win["size"][0] - 2 * cfg["padX"]) // cw))
        nrows = max(1, int((win["size"][1] - 2 * cfg["padY"]) // ch))
    ox = win["at"][0] + cfg["padX"]
    oy = win["at"][1] + cfg["padY"]
    rows, wraps = grid_rows(text.rstrip("\n"), cols, nrows)
    items = []
    for r, row in enumerate(rows):
        c = 0
        while c < len(row):
            if row[c].strip() == "" and row[c] != "":
                c += 1
                continue
            if row[c] == "":
                c += 1
                continue
            start = c
            while c < len(row) and (row[c] == "" or row[c].strip() != ""):
                c += 1
            items.append({
                "id": len(items), "row": r, "col": start, "len": c - start,
                "text": "".join(row[start:c]),
                "rect": [round(ox + start * cw), round(oy + r * ch), round((c - start) * cw), round(ch)],
            })
    return {
        "kind": "terminal",
        "mode": mode,
        "rows": rows,
        "wraps": wraps,
        "items": items,
        "grid": {"x": ox, "y": oy, "cellWidth": cw, "cellHeight": ch, "cols": cols, "rows": nrows},
        "font": {"family": cfg["family"], "pointSize": cfg["size"]},
        "colors": {
            "foreground": "#" + colors.get("foreground", "dddddd"),
            "background": "#" + colors.get("background", "111111"),
            "selectionForeground": "#" + colors.get("selection-foreground", colors.get("background", "111111")),
            "selectionBackground": "#" + colors.get("selection-background", colors.get("foreground", "dddddd")),
        },
    }


# ------------------------------------------------------------------ AT-SPI --

def atspi():
    import gi
    gi.require_version("Atspi", "2.0")
    from gi.repository import Atspi
    return Atspi


class Scanner:
    def __init__(self, Atspi, win, mode):
        self.A = Atspi
        self.win = win
        self.mode = mode
        self.wx, self.wy = win["at"]
        self.ww, self.wh = win["size"]
        self.origin = (0, 0)
        self.clip = (self.wx, self.wy, self.ww, self.wh)
        self.items = []
        self.refs = []
        self.seen_rects = set()
        self.nodes = 0
        self.started = time.time()
        self.S = Atspi.StateType
        self.coord = Atspi.CoordType.SCREEN

    def find_app(self):
        desktop = self.A.get_desktop(0)
        pid = self.win.get("pid")
        apps = []
        for i in range(desktop.get_child_count()):
            app = desktop.get_child_at_index(i)
            if app is None:
                continue
            try:
                if app.get_process_id() == pid:
                    apps.append(app)
            except Exception:
                continue
        return apps

    def find_frame(self, apps):
        title = self.win.get("title", "")
        best, best_score = None, -1
        for app in apps:
            for i in range(app.get_child_count()):
                f = app.get_child_at_index(i)
                if f is None:
                    continue
                try:
                    states = f.get_state_set()
                    score = 0
                    if states.contains(self.S.ACTIVE):
                        score += 4
                    if states.contains(self.S.SHOWING) or states.contains(self.S.VISIBLE):
                        score += 1
                    name = f.get_name() or ""
                    if name and title and (name == title or name in title or title in name):
                        score += 2
                    if f.get_child_count() > 0:
                        score += 1
                except Exception:
                    continue
                if score > best_score:
                    best, best_score = f, score
        return best

    def extents(self, obj):
        try:
            e = self.A.Component.get_extents(obj, self.coord)
        except Exception:
            return None
        return self.to_screen(e.x, e.y, e.width, e.height)

    def to_screen(self, x, y, w, h, clip=None):
        if w <= 0 or h <= 0 or x < -10000 or y < -10000:
            return None
        sx = x - self.origin[0] + self.wx
        sy = y - self.origin[1] + self.wy
        cx, cy, cw, ch = clip or self.clip
        if sx + w <= cx or sy + h <= cy or sx >= cx + cw or sy >= cy + ch:
            return None
        return [sx, sy, w, h]

    def visible_center(self, rect):
        cx, cy, cw, ch = self.clip
        mx, my = rect[0] + rect[2] / 2, rect[1] + rect[3] / 2
        return cx <= mx < cx + cw and cy <= my < cy + ch

    def calibrate(self, frame):
        # GTK4 has no global coordinates on Wayland: SCREEN extents collapse to
        # the widget origin, WINDOW extents are correct relative to the surface.
        try:
            app = frame.get_application()
            tk, ver = (app.get_toolkit_name() or "").lower(), app.get_toolkit_version() or ""
            if tk == "gtk" and ver.startswith("4"):
                self.coord = self.A.CoordType.WINDOW
        except Exception:
            pass
        try:
            e = self.A.Component.get_extents(frame, self.coord)
            self.origin = (e.x, e.y)
        except Exception:
            self.origin = (0, 0)

    def outside(self, obj):
        try:
            e = self.A.Component.get_extents(obj, self.coord)
        except Exception:
            return False
        if e.width <= 1 and e.height <= 1:
            return e.x < -10000
        return self.to_screen(e.x, e.y, e.width, e.height) is None

    def budget_left(self):
        return self.nodes < MAX_NODES and time.time() - self.started < TIME_BUDGET

    def walk(self, obj, depth=0):
        if obj is None or depth > 80 or not self.budget_left():
            return
        self.nodes += 1
        try:
            states = obj.get_state_set()
            role = obj.get_role_name()
        except Exception:
            return
        # Some toolkits (WebKit) omit SHOWING on wrapper nodes, so prune by geometry.
        if depth > 0 and self.outside(obj):
            return
        if states.contains(self.S.DEFUNCT):
            return
        saved = self.clip
        if role in CLIP_ROLES:
            rect = self.extents(obj)
            if rect is not None:
                self.clip = intersect(self.clip, rect)
        try:
            if self.mode == "elements":
                self.visit_element(obj, role, states)
            else:
                self.visit_text(obj, role)
            try:
                n = obj.get_child_count()
            except Exception:
                return
            for i in range(min(n, 400)):
                try:
                    child = obj.get_child_at_index(i)
                except Exception:
                    continue
                self.walk(child, depth + 1)
        finally:
            self.clip = saved

    # ---- elements
    def visit_element(self, obj, role, states):
        if len(self.items) >= MAX_ELEMENTS:
            return
        names = action_names(self.A, obj)
        actionable = any(n and "focus" not in n for n in names)
        focusable = states.contains(self.S.FOCUSABLE)
        if not actionable and not (focusable and role in INTERACTIVE_ROLES):
            return
        if role in ("frame", "window", "application", "document web", "document frame", "scroll pane", "viewport"):
            return
        rect = self.extents(obj)
        if rect is None:
            return
        if rect[2] >= self.ww * 0.95 and rect[3] >= self.wh * 0.9:
            return
        for it in self.items:
            if it["rect"] == rect:
                return
        self.add(obj, rect, {"role": role, "name": (obj.get_name() or "")[:80]})

    # ---- words
    def visit_text(self, obj, role):
        if len(self.items) >= MAX_WORDS or role in TEXT_ROLES_SKIP:
            return
        try:
            if obj.get_text_iface() is None:
                return
            count = self.A.Text.get_character_count(obj)
        except Exception:
            return
        if count <= 0:
            return
        objrect = self.extents(obj)
        if objrect is None:
            return
        try:
            text = self.A.Text.get_text(obj, 0, min(count, 200000))
        except Exception:
            return
        words = [(m.start(), m.end(), m.group()) for m in WORD_RE.finditer(text)]
        if not words:
            return
        # Probe the first word; toolkits like Qt return garbage range extents.
        probe = self.raw_range(obj, *words[0][:2])
        if probe is None and len(words) > 1:
            probe = self.raw_range(obj, *words[-1][:2])
        if probe is None:
            self.estimate_words(obj, text, words, objrect)
            return
        lo, hi = 0, len(words)
        if len(words) > 150:
            lo, hi = self.visible_window(obj, words)
        found = []
        for s, e, w in words[lo:hi]:
            if len(found) >= MAX_WORDS or not self.budget_left():
                break
            rect = self.range_rect(obj, s, e)
            if rect is not None and rect[2] >= 3:
                found.append((tuple(rect), s, e, w))
        # Identical boxes for different words mean the toolkit is faking geometry
        # (placeholders, ellipsized labels); those can't be selected reliably.
        counts = {}
        for f in found:
            counts[f[0]] = counts.get(f[0], 0) + 1
        for rect, s, e, w in found:
            if counts[rect] == 1 and rect not in self.seen_rects:
                self.add(obj, list(rect), {"text": w[:120], "start": s, "end": e})

    def raw_range(self, obj, s, e):
        try:
            r = self.A.Text.get_range_extents(obj, s, e, self.coord)
        except Exception:
            return None
        if r.width <= 0 or r.height <= 0 or r.x < -10000:
            return None
        return r

    def char_box(self, obj, i):
        try:
            c = self.A.Text.get_character_extents(obj, i, self.coord)
        except Exception:
            return None
        if c.width <= 0 or c.height <= 0:
            return None
        return c

    def range_rect(self, obj, s, e):
        r = self.raw_range(obj, s, e)
        if r is None:
            return None
        x1, y1, x2, y2 = r.x, r.y, r.x + r.width, r.y + r.height
        # GTK4 reports only the first glyph for ranges; widen with the last glyph.
        if e - s > 1:
            last = self.char_box(obj, e - 1)
            if last is not None and abs(last.y - r.y) < max(4, r.height / 2) and last.x + last.width > x2:
                x2 = last.x + last.width
        return self.to_screen(x1, y1, x2 - x1, y2 - y1)

    def visible_window(self, obj, words):
        """Binary search the slice of words whose y lies within the window."""
        top, bottom = self.wy, self.wy + self.wh

        def y_of(i):
            r = self.raw_range(obj, words[i][0], words[i][1])
            if r is None:
                return None
            return r.y - self.origin[1] + self.wy

        def search(pred):
            lo, hi = 0, len(words)
            while lo < hi:
                mid = (lo + hi) // 2
                y = y_of(mid)
                if y is None or pred(y):
                    hi = mid
                else:
                    lo = mid + 1
            return lo

        first = search(lambda y: y + 40 >= top)
        last = search(lambda y: y > bottom)
        return max(0, first - 2), min(len(words), last + 2)

    def estimate_words(self, obj, text, words, objrect):
        """Fallback for toolkits without character geometry (Qt): lay text out
        on a monospace-ish grid inside the object's box."""
        lines = text.replace("\u2029", "\n").replace("\u2028", "\n").split("\n")
        if len(lines) > 400:
            return
        ox, oy, ow, oh = objrect
        line_h = 20
        size = 0
        try:
            attrs = self.A.Text.get_attribute_run(obj, 0, True)[0] or {}
            size = int(float(attrs.get("size", "0").rstrip("pt") or 0))
        except Exception:
            pass
        if size:
            line_h = round(size * 96 / 72 * 1.45)
        char_w = line_h * 0.45
        offset = 0
        for row, line in enumerate(lines):
            for m in WORD_RE.finditer(line):
                if len(self.items) >= MAX_WORDS:
                    return
                x = ox + 4 + m.start() * char_w
                y = oy + 4 + row * line_h
                if y > oy + oh or y > self.wy + self.wh:
                    return
                self.add(obj, [int(x), int(y), int(len(m.group()) * char_w), line_h],
                         {"text": m.group()[:120], "start": offset + m.start(), "end": offset + m.end(), "estimated": True})
            offset += len(line) + 1

    def add(self, obj, rect, extra):
        if not self.visible_center(rect) or len(self.items) >= (MAX_WORDS if self.mode == "words" else MAX_ELEMENTS):
            return
        self.seen_rects.add(tuple(int(v) for v in rect))
        item = {"id": len(self.refs), "rect": [int(v) for v in rect]}
        item.update(extra)
        self.items.append(item)
        self.refs.append(obj)


def action_names(A, obj):
    try:
        if obj.get_action_iface() is None:
            return []
        n = A.Action.get_n_actions(obj)
    except Exception:
        return []
    names = []
    for i in range(n):
        try:
            names.append((A.Action.get_name(obj, i) or "").lower())
        except Exception:
            names.append("")
    return names


def atspi_session(win, mode):
    Atspi = atspi()
    sc = Scanner(Atspi, win, mode)
    apps = sc.find_app()
    if not apps:
        return None, {"kind": "error", "message": "%s does not expose accessibility (restart it after enabling a11y)" % win.get("class", "window")}
    frame = sc.find_frame(apps)
    if frame is None:
        return None, {"kind": "error", "message": "No accessible window found for %s" % win.get("class")}
    sc.calibrate(frame)
    sc.walk(frame)
    if not sc.items:
        return sc, {"kind": "error", "message": "No %s found in %s" % ("elements" if mode == "elements" else "words", win.get("class"))}
    return sc, {"kind": "atspi", "mode": mode, "items": sc.items}


def selection_matches(A, obj, s, e):
    try:
        for i in range(A.Text.get_n_selections(obj)):
            r = A.Text.get_selection(obj, i)
            if r.start_offset == s and r.end_offset == e:
                return True
    except Exception:
        pass
    return False


def pointer_select(rect):
    import vpointer
    x, y, w, h = rect
    cy = y + h / 2
    # Start just inside the first glyph's left half, end inside the last glyph's right half.
    vpointer.drag(x + min(2, w / 4), cy, x + w - min(1, w / 6), cy)
    return True


def primary_text():
    try:
        return subprocess.run(["wl-paste", "--primary", "--no-newline"], capture_output=True,
                              text=True, timeout=1).stdout
    except Exception:
        return ""


def select_word(sc, obj, item):
    """Make a real, toolkit-owned selection so Shift+Arrow and Ctrl+C keep working.

    A pointer drag is preferred: it also moves keyboard focus and the caret,
    which AT-SPI selection requests do not. AT-SPI is the fallback when the
    word geometry is only estimated or the drag did not produce the word.
    """
    A = sc.A
    s, e = item["start"], item["end"]
    word = item["text"]

    def attempt(fn, *args):
        try:
            return fn(*args)
        except Exception:
            return False

    if not item.get("estimated"):
        pointer_select(item["rect"])
        time.sleep(0.08)
        if selection_matches(A, obj, s, e) or primary_text() == word:
            return True
    editable = attempt(lambda: obj.get_state_set().contains(A.StateType.EDITABLE))
    if editable:
        attempt(A.Component.grab_focus, obj)
        attempt(A.Text.set_caret_offset, obj, e)
    if attempt(A.Text.get_n_selections, obj):
        attempt(A.Text.set_selection, obj, 0, s, e)
    if not selection_matches(A, obj, s, e):
        attempt(A.Text.add_selection, obj, s, e)
    time.sleep(0.05)
    if selection_matches(A, obj, s, e) or primary_text() == word:
        return True
    if item.get("estimated"):
        pointer_select(item["rect"])
        return True
    return False


def do_action(sc, cmd, idx):
    A = sc.A
    obj = sc.refs[idx]
    item = sc.items[idx]
    if cmd == "select":
        return select_word(sc, obj, item)
    def has_state(state):
        try:
            return obj.get_state_set().contains(state)
        except Exception:
            return False

    def click():
        import vpointer
        x, y, w, h = item["rect"]
        vpointer.drag(x + w / 2, y + h / 2, x + w / 2, y + h / 2, steps=1)
        return True

    # Text fields: a real click is the only thing that reliably focuses them
    # (GTK4 ignores grab_focus, and an entry's "activate" action means Enter).
    if cmd in ("focus", "activate") and has_state(A.StateType.EDITABLE):
        return click()
    if cmd == "focus":
        try:
            A.Component.grab_focus(obj)
        except Exception:
            pass
        time.sleep(0.05)
        return has_state(A.StateType.FOCUSED)
    if cmd == "activate":
        names = action_names(A, obj)
        preferred = ("click", "press", "activate", "jump", "toggle", "open", "select", "expand or contract", "showmenu")
        for p in preferred:
            for i, name in enumerate(names):
                if name == p:
                    try:
                        return A.Action.do_action(obj, i)
                    except Exception:
                        pass
        for i, name in enumerate(names):
            if "focus" not in name and "." not in name:
                try:
                    return A.Action.do_action(obj, i)
                except Exception:
                    pass
        return click()
    return False


def main():
    if len(sys.argv) < 3 or sys.argv[1] != "session" or sys.argv[2] not in ("elements", "words"):
        print(__doc__, file=sys.stderr)
        return 2
    mode = sys.argv[2]
    win = active_window()
    if not win or not win.get("address"):
        out({"kind": "error", "message": "No focused window"})
        return 0
    mon = monitor_for(win) or {}
    header = {
        "window": {"x": win["at"][0], "y": win["at"][1], "width": win["size"][0], "height": win["size"][1],
                   "class": win.get("class", ""), "address": win["address"]},
        "monitor": {"name": mon.get("name", ""), "x": mon.get("x", 0), "y": mon.get("y", 0),
                    "scale": mon.get("scale", 1)},
    }
    sc = None
    tags = [t.rstrip("*") for t in win.get("tags", [])]
    if is_foot(win):
        if mode == "words":
            result = terminal_session(win, mode)
        else:
            result = {"kind": "error", "message": "Element hints are not available in terminals; use word hints"}
    else:
        try:
            sc, result = atspi_session(win, mode)
        except Exception as exc:
            result = {"kind": "error", "message": "AT-SPI failed: %s" % exc}
        if result.get("kind") == "error" and "terminal" in tags:
            result["message"] += " (only foot is supported for terminal word hints)"
    result.update(header)
    out(result)
    if sc is None:
        return 0
    for line in sys.stdin:
        parts = line.split()
        if not parts or parts[0] == "quit":
            break
        if len(parts) == 2 and parts[1].isdigit() and int(parts[1]) < len(sc.refs):
            ok = do_action(sc, parts[0], int(parts[1]))
            out({"done": parts[0], "ok": bool(ok)})
            break
    return 0


if __name__ == "__main__":
    sys.exit(main())
