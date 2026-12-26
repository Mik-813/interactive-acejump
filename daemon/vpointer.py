"""Minimal pure-Python Wayland client for zwlr_virtual_pointer_v1 (move & click)."""
import os
import socket
import struct
import time

from daemon.capture import list_monitors

BTN_LEFT = 0x110
SUBPIXEL_SCALE = 100
ROUNDTRIP_TIMEOUT_S = 2.0


def compute_extent(monitors):
    """Compute bounding layout box (x0, y0, width, height) in logical coordinates."""
    if not monitors:
        raise RuntimeError("No active monitors found for virtual pointer extent")
    x0 = min(float(m["x"]) for m in monitors)
    y0 = min(float(m["y"]) for m in monitors)
    x1 = max(float(m["x"]) + float(m["w"]) for m in monitors)
    y1 = max(float(m["y"]) + float(m["h"]) for m in monitors)
    ew = x1 - x0
    eh = y1 - y0
    if ew <= 0 or eh <= 0:
        raise RuntimeError("Invalid monitor layout extent")
    return x0, y0, ew, eh


def encode_motion_absolute(x, y, extent, subpixel_scale=SUBPIXEL_SCALE):
    """Map logical layout coordinates (x, y) into clamped unsigned (ix, iy, iw, ih)."""
    ex, ey, ew, eh = extent
    iw = max(1, int(round(ew * subpixel_scale)))
    ih = max(1, int(round(eh * subpixel_scale)))
    ix = int(round((float(x) - ex) * subpixel_scale))
    iy = int(round((float(y) - ey) * subpixel_scale))
    ix = max(0, min(iw, ix))
    iy = max(0, min(ih, iy))
    return ix, iy, iw, ih


class VirtualPointer:
    def __init__(self):
        path = os.path.join(
            os.environ["XDG_RUNTIME_DIR"],
            os.environ.get("WAYLAND_DISPLAY", "wayland-0"),
        )
        self.next_id = 2
        self.buf = b""
        self.globals = {}
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(ROUNDTRIP_TIMEOUT_S)
        try:
            self.sock.connect(path)
            self._setup()
        except BaseException:
            self.sock.close()
            raise

    def _setup(self):
        registry = self.new_id()
        self.send(1, 1, struct.pack("<I", registry))
        self.roundtrip()
        seat = self.bind(registry, "wl_seat", 1)
        manager = self.bind(registry, "zwlr_virtual_pointer_manager_v1", 1)
        self.ptr = self.new_id()
        self.send(manager, 0, struct.pack("<II", seat, self.ptr))
        self.roundtrip()
        self.extent = layout_extent()

    def new_id(self):
        i = self.next_id
        self.next_id += 1
        return i

    def send(self, obj, opcode, payload=b""):
        self.sock.sendall(
            struct.pack("<II", obj, ((8 + len(payload)) << 16) | opcode) + payload
        )

    @staticmethod
    def string(s):
        b = s.encode() + b"\0"
        return struct.pack("<I", len(b)) + b + b"\0" * (-len(b) % 4)

    def bind(self, registry, interface, version):
        if interface not in self.globals:
            raise RuntimeError(f"compositor lacks {interface}")
        name, _ = self.globals[interface]
        oid = self.new_id()
        self.send(
            registry,
            0,
            struct.pack("<I", name) + self.string(interface) + struct.pack("<II", version, oid),
        )
        return oid

    def _fill(self, size, deadline):
        """Read until the buffer holds `size` bytes."""
        while len(self.buf) < size:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("wayland compositor did not answer in time")
            self.sock.settimeout(remaining)
            chunk = self.sock.recv(65536)
            if not chunk:
                raise RuntimeError("wayland connection closed")
            self.buf += chunk

    def roundtrip(self):
        cb = self.new_id()
        self.send(1, 0, struct.pack("<I", cb))
        deadline = time.monotonic() + ROUNDTRIP_TIMEOUT_S
        while True:
            self._fill(8, deadline)
            obj, word = struct.unpack_from("<II", self.buf)
            size, opcode = word >> 16, word & 0xFFFF
            if size < 8:
                raise RuntimeError("malformed wayland message")
            self._fill(size, deadline)
            body, self.buf = self.buf[8:size], self.buf[size:]
            if obj == 1 and opcode == 0:
                _, code, n = struct.unpack_from("<III", body)
                raise RuntimeError(
                    f"wayland error {code}: {body[12:12 + n - 1].decode(errors='replace')}"
                )
            if obj == 2 and opcode == 0:
                name, n = struct.unpack_from("<II", body)
                iface = body[8:8 + n - 1].decode()
                ver = struct.unpack_from("<I", body, 8 + n + (-n % 4))[0]
                self.globals[iface] = (name, ver)
            if obj == cb and opcode == 0:
                return

    @staticmethod
    def now():
        return int(time.monotonic() * 1000) & 0xFFFFFFFF

    def move(self, x, y):
        ix, iy, iw, ih = encode_motion_absolute(x, y, self.extent)
        self.send(
            self.ptr,
            1,
            struct.pack("<IIIII", self.now(), ix, iy, iw, ih),
        )
        self.send(self.ptr, 4)

    def button(self, pressed, button=BTN_LEFT):
        self.send(self.ptr, 2, struct.pack("<III", self.now(), button, 1 if pressed else 0))
        self.send(self.ptr, 4)

    def flush(self):
        self.roundtrip()

    def close(self):
        try:
            self.send(self.ptr, 8)
            self.roundtrip()
        finally:
            self.sock.close()


def layout_extent():
    return compute_extent(list_monitors())


def click(x, y, hover_only=False, button=BTN_LEFT):
    """Move pointer to logical layout coordinates (x, y) and optionally click."""
    vp = VirtualPointer()
    try:
        vp.move(x, y)
        vp.flush()
        if not hover_only:
            time.sleep(0.02)
            vp.button(True, button=button)
            vp.flush()
            time.sleep(0.025)
            vp.button(False, button=button)
            vp.flush()
    finally:
        vp.close()
