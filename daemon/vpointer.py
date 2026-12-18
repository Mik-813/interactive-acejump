"""Minimal pure-Python Wayland client for zwlr_virtual_pointer_v1 (move & click)."""
import json
import os
import socket
import struct
import subprocess
import time

BTN_LEFT = 0x110


class VirtualPointer:
    def __init__(self):
        path = os.path.join(
            os.environ["XDG_RUNTIME_DIR"],
            os.environ.get("WAYLAND_DISPLAY", "wayland-0"),
        )
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.connect(path)
        self.next_id = 2
        self.buf = b""
        self.globals = {}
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

    def roundtrip(self):
        cb = self.new_id()
        self.send(1, 0, struct.pack("<I", cb))
        self.sock.settimeout(2)
        while True:
            while len(self.buf) < 8:
                chunk = self.sock.recv(65536)
                if not chunk:
                    raise RuntimeError("wayland connection closed")
                self.buf += chunk
            obj, word = struct.unpack_from("<II", self.buf)
            size, opcode = word >> 16, word & 0xFFFF
            while len(self.buf) < size:
                self.buf += self.sock.recv(65536)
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
        ex, ey, ew, eh = self.extent
        self.send(
            self.ptr,
            1,
            struct.pack("<IIIII", self.now(), int(round(x - ex)), int(round(y - ey)), ew, eh),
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
    mons = json.loads(
        subprocess.run(["hyprctl", "monitors", "-j"], capture_output=True, text=True, check=True).stdout
    )
    boxes = []
    for m in mons:
        s = m.get("scale") or 1
        w, h = m["width"] / s, m["height"] / s
        if m.get("transform", 0) % 2:
            w, h = h, w
        boxes.append((m["x"], m["y"], m["x"] + w, m["y"] + h))
    x0 = min(b[0] for b in boxes)
    y0 = min(b[1] for b in boxes)
    return x0, y0, int(round(max(b[2] for b in boxes) - x0)), int(round(max(b[3] for b in boxes) - y0))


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
