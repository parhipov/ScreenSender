"""The Linux side of ScreenSender (Raspberry Pi OS and other Linux PCs): the screen and the input.

server.py imports it only on Linux. The screen is whichever of these is there, looked for again
on every layout check, so a desktop that comes up after the server is still found:

  wayland  a wlroots compositor (labwc, wayfire, sway): the picture comes over wlr-screencopy on a
           connection kept open (grim per frame when that fails), wlr-randr lists outputs
  x11      an X server: mss, as on Windows
  fb       no desktop, a program drawing straight into /dev/fb0 (Qt's linuxfb, the text console)

Mouse and keys go through /dev/uinput: a virtual mouse and keyboard that all three read.
Text in any language goes through wtype (Wayland) or xdotool (X11); without them only ASCII is
typed, as US-layout keys. On X11 without uinput access, xdotool does all of the input.
"""

import ctypes
import ctypes.util
import fcntl
import glob
import mmap
import os
import re
import shutil
import socket
import stat
import struct
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import mss
import numpy as np

MSS = getattr(mss, "MSS", None) or mss.mss  # mss 10 renamed the class

FB_DEVICE = "/dev/fb0"
UINPUT = "/dev/uinput"
TOOL_TIMEOUT = 10
# Shown when there is no screen at all, so the server still starts and answers /health.
NO_SCREEN = {"left": 0, "top": 0, "width": 640, "height": 360}


def log(text):
    """server.py replaces it with its own timestamped log."""
    print(text, flush=True)


# ---------------------------------------------------------------- which screen

_session = None
_layout = dict(NO_SCREEN)   # the whole desktop, as the last monitors() call saw it
_lock = threading.Lock()


def _is_socket(path):
    try:
        return stat.S_ISSOCK(os.stat(path).st_mode)
    except OSError:
        return False


def _runtime_dir():
    return os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"


def _wayland_display():
    rd = _runtime_dir()
    name = os.environ.get("WAYLAND_DISPLAY")
    if name and _is_socket(name if name.startswith("/") else os.path.join(rd, name)):
        return name
    for path in sorted(glob.glob(os.path.join(rd, "wayland-*"))):
        if not path.endswith(".lock") and _is_socket(path):
            return os.path.basename(path)
    return None


def _x_display():
    name = os.environ.get("DISPLAY", "")
    m = re.fullmatch(r":(\d+)(\.\d+)?", name)
    if name and not m:
        return name  # a remote display: taken on trust
    if m and _is_socket(f"/tmp/.X11-unix/X{m.group(1)}"):
        return name
    for path in sorted(glob.glob("/tmp/.X11-unix/X*")):
        if _is_socket(path):
            return ":" + path.rsplit("X", 1)[1]
    return None


def session():
    """'wayland', 'x11', 'fb' or None. Sets the variables grim, wtype and xdotool look for.

    Wayland first: Xwayland makes an X socket too, but X clients see only its own windows there.
    """
    global _session
    with _lock:
        found = None
        wl = _wayland_display()
        if wl:
            os.environ["WAYLAND_DISPLAY"] = wl
            os.environ.setdefault("XDG_RUNTIME_DIR", _runtime_dir())
            found = "wayland"
        else:
            x = _x_display()
            if x:
                os.environ["DISPLAY"] = x
                auth = Path.home() / ".Xauthority"
                if "XAUTHORITY" not in os.environ and auth.exists():
                    os.environ["XAUTHORITY"] = str(auth)
                found = "x11"
            elif os.access(FB_DEVICE, os.R_OK):
                found = "fb"
        if found != _session:
            what = {"wayland": f"Wayland ({os.environ.get('WAYLAND_DISPLAY')})",
                    "x11": f"X11 ({os.environ.get('DISPLAY')})",
                    "fb": f"the framebuffer ({FB_DEVICE})"}.get(found, "no screen (no Wayland, X11 or framebuffer)")
            log(f"screen: {what}")
            _session = found
        return found


def current_session():
    """The session as the last check found it; cheap, for every frame."""
    return _session


def _tool(name):
    return shutil.which(name)


def _run(cmd, data=None, timeout=TOOL_TIMEOUT):
    r = subprocess.run(cmd, input=data, capture_output=True, timeout=timeout)
    if r.returncode:
        raise RuntimeError(f"{cmd[0]}: {(r.stderr or r.stdout).decode(errors='replace').strip() or r.returncode}")
    return r.stdout


# ---------------------------------------------------------------- monitors

def monitors():
    """Like mss: [the whole desktop, monitor 1, monitor 2, ...] as dicts of left, top, width, height."""
    global _layout
    s = session()
    try:
        if s == "x11":
            with MSS() as sct:
                mons = [dict(m) for m in sct.monitors]
        elif s == "wayland":
            mons = _wayland_monitors()
        elif s == "fb":
            info = fb_info()
            mons = [{"left": 0, "top": 0, "width": info.width, "height": info.height}]
            mons.insert(0, dict(mons[0]))
        else:
            mons = [dict(NO_SCREEN), dict(NO_SCREEN)]
    except Exception as e:  # noqa: BLE001 - the screen went away between the check and the call
        log(f"cannot list monitors ({s}): {e}")
        mons = [dict(_layout), dict(_layout)]
    _layout = dict(mons[0])
    return mons


def _union(outs):
    left, top = min(m["left"] for m in outs), min(m["top"] for m in outs)
    right = max(m["left"] + m["width"] for m in outs)
    bottom = max(m["top"] + m["height"] for m in outs)
    return {"left": left, "top": top, "width": right - left, "height": bottom - top}


ROTATED = {"90", "270", "flipped-90", "flipped-270"}
_grim_size = (0.0, None)
_randr_problem = None


def parse_wlr_randr(text):
    """Enabled outputs from wlr-randr's text output (its --json is missing from older versions):

    HDMI-A-1 "Some Monitor"
      Enabled: yes
      Modes:
        1920x1080 px, 60.000000 Hz (preferred, current)
      Position: 0,0
      Transform: normal
      Scale: 1.000000
    """
    outs, o = [], None
    for line in text.splitlines() + [""]:
        if line and not line[0].isspace() or not line:  # an output starts (or the text ends)
            if o and o.get("enabled", True) and "mode" in o:
                w, h = o["mode"]
                if o.get("transform", "normal") in ROTATED:
                    w, h = h, w
                scale = o.get("scale", 1.0) or 1.0
                outs.append({"left": o.get("x", 0), "top": o.get("y", 0),
                             "width": round(w / scale), "height": round(h / scale), "name": o["name"]})
            o = {"name": line.split()[0]} if line else None
            continue
        if o is None:
            continue
        key, _, value = line.strip().partition(":")
        value = value.strip()
        if key == "Enabled":
            o["enabled"] = value == "yes"
        elif key == "Position":
            o["x"], o["y"] = (int(v) for v in value.split(","))
        elif key == "Transform":
            o["transform"] = value
        elif key == "Scale":
            o["scale"] = float(value)
        else:
            m = re.match(r"\s*(\d+)x(\d+) px.*\bcurrent\b", line)
            if m:
                o["mode"] = int(m.group(1)), int(m.group(2))
    return outs


def _wayland_monitors():
    global _grim_size, _randr_problem
    outs = []
    if _tool("wlr-randr"):
        try:
            outs = parse_wlr_randr(_run(["wlr-randr"]).decode(errors="replace"))
        except Exception as e:  # noqa: BLE001 - then one picture of everything
            if str(e) != _randr_problem:
                log(f"wlr-randr: {e}")
                _randr_problem = str(e)
    if not outs:
        # Without the output list the whole desktop is one monitor, as big as grim's picture.
        t, size = _grim_size
        if size is None or time.monotonic() - t > 30:
            w, h, _ = _ppm_header(_run(["grim", "-t", "ppm", "-"]))
            _grim_size = (time.monotonic(), (w, h))
        w, h = _grim_size[1]
        outs = [{"left": 0, "top": 0, "width": w, "height": h}]
    outs.sort(key=lambda m: (m["left"], m["top"]))
    return [_union(outs)] + outs


# ---------------------------------------------------------------- capture

class _Capture:
    session = None

    def stale(self):
        """The screen changed kind (the console gave way to a desktop): open the capture anew."""
        return current_session() != self.session

    def close(self):
        pass


class X11Capture(_Capture):
    name = "X11"
    session = "x11"

    def __init__(self, monitor):
        self.monitor = monitor
        self._sct = MSS()

    def grab(self):
        shot = self._sct.grab(self.monitor)
        return np.frombuffer(shot.bgra, np.uint8).reshape(shot.height, shot.width, 4)

    def close(self):
        # Once only: when the X server has gone, mss frees the connection and then raises, so a
        # second close would free it again and abort the whole process.
        sct, self._sct = self._sct, None
        if sct is not None:
            try:
                sct.close()
            except Exception:  # noqa: BLE001 - the connection is gone either way
                pass


def _ppm_header(data):
    m = re.match(rb"P6\s+(\d+)\s+(\d+)\s+(\d+)\s", data)
    if not m or m.group(3) != b"255":
        raise RuntimeError("grim returned no PPM picture")
    return int(m.group(1)), int(m.group(2)), m.end()


def ppm_to_array(data):
    w, h, start = _ppm_header(data)
    return np.frombuffer(data, np.uint8, count=w * h * 3, offset=start).reshape(h, w, 3)


class WaylandCapture(_Capture):
    """grim, once per frame: what is left when the screen copy over our own connection fails.
    Several times slower: a process, a Wayland connection and 6 MB through a pipe per picture."""

    name = "Wayland (grim)"
    session = "wayland"

    def __init__(self, monitor, cursor=True):
        if not _tool("grim"):
            raise RuntimeError("grim is not installed (sudo apt install grim)")
        self.monitor = monitor
        self._cursor = ["-c"] if cursor else []
        self._last = None

    def stale(self):
        # Time to try the screen copy again: open_capture does, and comes back here if it fails.
        return super().stale() or time.monotonic() >= _screencopy_retry_at

    def grab(self):
        m = self.monitor
        data = _run(["grim", *self._cursor, "-t", "ppm",
                     "-g", f"{m['left']},{m['top']} {m['width']}x{m['height']}", "-"])
        if data == self._last:
            return None  # the same picture: nothing to scale and compare
        self._last = data
        return ppm_to_array(data)


class _Wayland:
    """A connection to the compositor in Wayland's wire format: as much of it as the screen copy needs.

    A message is the object's id, then the opcode and the message's size as two halves of a word,
    then the arguments as 32-bit words. A string is its length with the final zero, the bytes and
    padding to a word. A file descriptor travels beside the message, not in it.
    """

    def __init__(self):
        name = os.environ.get("WAYLAND_DISPLAY") or "wayland-0"
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            self.sock.settimeout(TOOL_TIMEOUT)
            self.sock.connect(name if name.startswith("/") else os.path.join(_runtime_dir(), name))
        except Exception:
            self.sock.close()
            raise
        self._buf = b""
        self._next, self._free = 2, []  # object ids; 1 is the display itself

    def close(self):
        self.sock.close()

    def new_id(self):
        # Ids the compositor has let go of are used again; otherwise its table grows with every frame.
        if self._free:
            return self._free.pop()
        self._next += 1
        return self._next - 1

    @staticmethod
    def string(text):
        data = text.encode() + b"\0"
        return struct.pack("<I", len(data)) + data + b"\0" * (-len(data) % 4)

    def send(self, obj, opcode, payload=b"", fds=()):
        msg = struct.pack("<IHH", obj, opcode, 8 + len(payload)) + payload
        self.sock.settimeout(TOOL_TIMEOUT)
        if fds:
            socket.send_fds(self.sock, [msg], list(fds))
        else:
            self.sock.sendall(msg)

    def read(self, timeout):
        """The events that have arrived, as (object, opcode, payload); waits up to timeout for the first."""
        events = []
        while True:
            while len(self._buf) >= 8:
                obj, opcode, size = struct.unpack_from("<IHH", self._buf)
                if size < 8:
                    raise RuntimeError("Wayland: a message that cannot be")
                if len(self._buf) < size:
                    break
                payload, self._buf = self._buf[8:size], self._buf[size:]
                if obj == 1 and opcode == 0:  # wl_display.error: the connection is over
                    about, code, n = struct.unpack_from("<III", payload)
                    raise RuntimeError(f"Wayland error {code} on object {about}: "
                                       f"{payload[12:12 + max(n - 1, 0)].decode(errors='replace')}")
                if obj == 1 and opcode == 1:  # wl_display.delete_id
                    self._free.append(struct.unpack("<I", payload)[0])
                else:
                    events.append((obj, opcode, payload))
            if events:
                return events
            self.sock.settimeout(max(timeout, 0.001))
            try:
                chunk = self.sock.recv(65536)
            except TimeoutError:
                return events
            if not chunk:
                raise RuntimeError("the compositor closed the connection")
            self._buf += chunk

    def roundtrip(self, handle):
        """Passes events to handle(object, opcode, payload) until the compositor has answered all that was sent."""
        callback = self.new_id()
        self.send(1, 0, struct.pack("<I", callback))  # wl_display.sync
        end = time.monotonic() + TOOL_TIMEOUT
        while True:
            done = False
            for obj, opcode, payload in self.read(end - time.monotonic()):
                if obj == callback:
                    done = True
                else:
                    handle(obj, opcode, payload)
            if done:
                return
            if time.monotonic() >= end:
                raise RuntimeError("the compositor does not answer")


SCREENCOPY = "zwlr_screencopy_manager_v1"
# wl_shm formats the picture may come in, as the byte order Pillow reads: XRGB, ARGB, XBGR, ABGR 8888.
SHM_RAW = {0x34325258: "BGRX", 0x34325241: "BGRX", 0x34324258: "RGBX", 0x34324241: "RGBX"}
# After a failure grim is used this long before the screen copy is tried again.
SCREENCOPY_RETRY = 30.0
_screencopy_retry_at = 0.0
_screencopy_problem = None


def _screencopy_failed(e):
    global _screencopy_retry_at, _screencopy_problem
    _screencopy_retry_at = time.monotonic() + SCREENCOPY_RETRY
    if str(e) != _screencopy_problem:  # tried again every SCREENCOPY_RETRY: said once
        log(f"Wayland screen copy unavailable ({e}); using grim")
        _screencopy_problem = str(e)


class ScreencopyCapture(_Capture):
    """wlr-screencopy over one connection kept open: the compositor copies the output into shared
    memory, and from the second picture on answers only when something on the screen has changed.

    On a Pi 4 a picture takes about 60 ms and next to no CPU of ours; grim per frame took 200 ms
    and 90 ms of CPU. A still screen costs nothing, and a change arrives as soon as it is drawn.
    """

    name = "Wayland"
    session = "wayland"
    WAIT = 0.1        # grab() waits this long for a change, then says "the same picture"
    FIRST_WAIT = 1.0  # ... and this long for a picture asked for at once
    REFRESH = 1.0     # a wait for a change is given up after this long and a picture taken anyway
    GAP = 1.0         # grab() not called this long: nobody watched, the answer waiting may be old
    GIVE_UP = 5.0     # no picture this long after asking for one at once: the compositor is stuck

    def __init__(self, monitor, cursor=True):
        self.monitor = monitor
        self.raw = "BGRX"  # the byte order of grab()'s pixels, for server.py
        self._cursor = int(bool(cursor))
        self._frame = None        # the frame asked for and not answered yet
        self._with_damage = False
        self._asked = self._called = 0.0
        self._have = False        # the compositor counts changes from a picture we have got
        self._y_invert = False
        self._geom = self._mm = self._pool = self._buffer = None
        self._wl = _Wayland()
        try:
            self._setup()
        except Exception:
            self.close()
            raise

    def _setup(self):
        wl = self._wl
        registry = wl.new_id()
        wl.send(1, 1, struct.pack("<I", registry))  # wl_display.get_registry
        found = {}

        def on_global(obj, opcode, p):
            if obj == registry and opcode == 0:
                name, n = struct.unpack_from("<II", p)
                version = struct.unpack_from("<I", p, 8 + n + (-n % 4))[0]
                found.setdefault(p[8:8 + n - 1].decode(), []).append((name, version))

        wl.roundtrip(on_global)
        if SCREENCOPY not in found or "wl_shm" not in found:
            raise RuntimeError("the compositor has no wlr-screencopy")

        def bind(interface, name, have, want):
            obj, version = wl.new_id(), min(have, want)
            wl.send(registry, 0, struct.pack("<I", name) + wl.string(interface) + struct.pack("<II", version, obj))
            return obj, version

        self._shm, _ = bind("wl_shm", *found["wl_shm"][0], 1)
        self._manager, self._version = bind(SCREENCOPY, *found[SCREENCOPY][0], 3)
        outputs = {bind("wl_output", name, have, 4)[0]: {"x": 0, "y": 0, "transform": 0, "name": None}
                   for name, have in found.get("wl_output", [])}

        def on_output(obj, opcode, p):
            o = outputs.get(obj)
            if o is None:
                return
            if opcode == 0:    # geometry: x, y, ..., the transform last
                o["x"], o["y"] = struct.unpack_from("<ii", p)
                o["transform"] = struct.unpack_from("<i", p, len(p) - 4)[0]
            elif opcode == 4:  # name, as wlr-randr prints it
                n = struct.unpack_from("<I", p)[0]
                o["name"] = p[4:4 + n - 1].decode(errors="replace")

        wl.roundtrip(on_output)
        self._output = self._pick(outputs)

    def _pick(self, outputs):
        """The output that is this monitor. A picture of several outputs together is grim's work."""
        m = self.monitor
        if len(outputs) == 1:
            chosen = next(iter(outputs))
        else:
            # Only a single output's monitor has a name (see parse_wlr_randr); by position when
            # the compositor is too old to tell the outputs' names.
            named = [k for k, o in outputs.items() if m.get("name") and o["name"] == m["name"]]
            at = [k for k, o in outputs.items() if m.get("name") and (o["x"], o["y"]) == (m["left"], m["top"])]
            if not named and len(at) != 1:
                raise RuntimeError("no single output for this monitor" if outputs else "no outputs")
            chosen = (named or at)[0]
        if outputs[chosen]["transform"]:
            raise RuntimeError("the output is rotated")  # the copy comes unrotated; grim turns it
        return chosen

    def close(self):
        wl, self._wl = self._wl, None
        if wl:
            wl.close()
        self._mm = None  # unmapped when the last picture made from it is gone

    def _set_buffer(self, fmt, width, height, stride):
        if (fmt, width, height, stride) == self._geom:
            return
        if fmt not in SHM_RAW:
            raise RuntimeError(f"pixel format 0x{fmt:08x} is not supported")
        wl = self._wl
        if self._buffer:
            wl.send(self._buffer, 0)  # wl_buffer.destroy
            wl.send(self._pool, 1)    # wl_shm_pool.destroy
        size = stride * height
        fd = os.memfd_create("screensender")
        try:
            os.ftruncate(fd, size)
            self._mm = mmap.mmap(fd, size)
            self._pool, self._buffer = wl.new_id(), wl.new_id()
            wl.send(self._shm, 0, struct.pack("<Ii", self._pool, size), fds=[fd])  # create_pool
            wl.send(self._pool, 0, struct.pack("<IiiiiI", self._buffer, 0, width, height, stride, fmt))
        finally:
            os.close(fd)
        self._geom = (fmt, width, height, stride)
        self.raw = SHM_RAW[fmt]

    def _request(self, with_damage):
        self._frame = self._wl.new_id()
        self._with_damage = with_damage
        self._asked = time.monotonic()
        self._y_invert = False
        # capture_output: the frame, whether the pointer is drawn in, the output
        self._wl.send(self._manager, 0, struct.pack("<IiI", self._frame, self._cursor, self._output))

    def _drop(self):
        # What a dropped frame still sends is passed over: its id is no frame of ours any more.
        self._wl.send(self._frame, 1)  # destroy
        self._frame = None

    def _copy(self):
        if not self._buffer:
            raise RuntimeError("the compositor offers no shared-memory picture")
        # copy_with_damage answers when the output has changed since our last picture; copy, at once.
        self._wl.send(self._frame, 2 if self._with_damage else 0, struct.pack("<I", self._buffer))

    def _event(self, obj, opcode, p):
        """True when the picture asked for is in the buffer."""
        if obj != self._frame:
            return False
        if opcode == 0:    # buffer: the format and size to give it
            self._set_buffer(*struct.unpack("<IIII", p))
            if self._version < 3:
                self._copy()
        elif opcode == 6:  # buffer_done (version 3): every kind of buffer has been named
            self._copy()
        elif opcode == 1:  # flags
            self._y_invert = bool(struct.unpack("<I", p)[0] & 1)
        elif opcode == 2:  # ready
            self._drop()
            return True
        elif opcode == 3:  # failed: the output changed its mode or went away
            self._drop()
            raise RuntimeError("the compositor did not copy the screen")
        return False

    def grab(self):
        """(h, w, 4) pixels, good until the next call; None when the screen has not changed."""
        try:
            return self._grab()
        except Exception as e:
            _screencopy_failed(e)
            raise

    def _grab(self):
        now = time.monotonic()
        if self._frame is not None and (now - self._called > self.GAP
                                        or self._with_damage and now - self._asked > self.REFRESH):
            # The answer may be a picture from long ago (nobody watched meanwhile). And a long
            # wait is cut short in case the compositor does not count something as a change.
            self._drop()
            self._have = False
        self._called = now
        if self._frame is None:
            self._request(self._have and self._version >= 2)
        end = now + (self.WAIT if self._with_damage else self.FIRST_WAIT)
        ready = False
        while not ready:
            for event in self._wl.read(end - time.monotonic()):
                ready = self._event(*event) or ready
            if not ready and time.monotonic() >= end:
                if not self._with_damage and time.monotonic() - self._asked > self.GIVE_UP:
                    raise RuntimeError("the compositor gives no picture")
                return None
        self._have = True
        _fmt, w, h, stride = self._geom
        px = np.frombuffer(self._mm, np.uint8).reshape(h, stride)
        px = px.reshape(h, w, 4) if stride == w * 4 else px[:, :w * 4].reshape(h, w, 4)
        return px[::-1] if self._y_invert else px


FBIOGET_VSCREENINFO = 0x4600


@dataclass(frozen=True)
class FbInfo:
    width: int
    height: int
    yoffset: int
    bpp: int
    red: int      # bit offsets of the colors in a pixel
    blue: int
    stride: int   # bytes per line


def fb_info(path=FB_DEVICE):
    with open(path, "rb") as f:
        buf = bytearray(160)  # struct fb_var_screeninfo
        fcntl.ioctl(f.fileno(), FBIOGET_VSCREENINFO, buf)
    (xres, yres, _xv, _yv, _xoff, yoff, bpp, _gray, red, _rl, _rm, _green, _gl, _gm,
     blue, _bl, _bm) = struct.unpack_from("17I", buf)
    name = os.path.basename(os.path.realpath(path))
    try:
        stride = int(Path(f"/sys/class/graphics/{name}/stride").read_text())
    except (OSError, ValueError):
        stride = xres * bpp // 8
    return FbInfo(xres, yres, yoff, bpp, red, blue, stride)


def fb_to_array(raw, info):
    """The framebuffer's bytes as (h, w, 4) BGRX or (h, w, 3) RGB, as the grabber takes them."""
    h, w = info.height, info.width
    if info.bpp == 32:
        px = np.frombuffer(raw, np.uint8).reshape(h, info.stride)[:, :w * 4].reshape(h, w, 4)
        return px if info.blue == 0 else np.ascontiguousarray(px[..., :3])  # bytes R, G, B, X: as RGB
    if info.bpp == 24:
        px = np.frombuffer(raw, np.uint8).reshape(h, info.stride)[:, :w * 3].reshape(h, w, 3)
        return np.ascontiguousarray(px[..., ::-1]) if info.blue == 0 else px
    if info.bpp == 16:  # RGB565: the Pi's console and Qt's linuxfb
        px = np.frombuffer(raw, "<u2").reshape(h, info.stride // 2)[:, :w]
        if info.red == 0:  # BGR565
            px = ((px & 0x1F) << 11) | (px & 0x7E0) | (px >> 11)
        out = np.empty((h, w, 3), np.uint8)
        r, g, b = (px >> 11).astype(np.uint8), ((px >> 5) & 0x3F).astype(np.uint8), (px & 0x1F).astype(np.uint8)
        out[..., 0] = (r << 3) | (r >> 2)
        out[..., 1] = (g << 2) | (g >> 4)
        out[..., 2] = (b << 3) | (b >> 2)
        return out
    raise RuntimeError(f"{info.bpp} bits per pixel in the framebuffer is not supported")


class FbCapture(_Capture):
    """/dev/fb0: what a program without a desktop draws (Qt's linuxfb), or the text console.

    Programs drawing through DRM/KMS directly (Qt's eglfs, a Wayland compositor) do not show here.
    """

    name = "framebuffer"
    session = "fb"

    def __init__(self, monitor, path=FB_DEVICE):
        self.monitor = monitor
        self.info = fb_info(path)
        self._fd = os.open(path, os.O_RDONLY)
        self._last = None

    def grab(self):
        i = self.info
        size, offset = i.stride * i.height, i.stride * i.yoffset
        chunks, got = [], 0
        while got < size:
            chunk = os.pread(self._fd, size - got, offset + got)
            if not chunk:
                raise RuntimeError("the framebuffer is smaller than it says")
            chunks.append(chunk)
            got += len(chunk)
        raw = b"".join(chunks) if len(chunks) > 1 else chunks[0]
        if raw == self._last:
            return None
        self._last = raw
        return fb_to_array(raw, i)

    def close(self):
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None


def open_capture(monitor, cursor=True):
    """cursor: on Wayland the compositor draws the pointer into the picture (see cursor_pos)."""
    s = current_session() or session()
    if s == "x11":
        return X11Capture(monitor)
    if s == "wayland":
        global _screencopy_problem
        if time.monotonic() >= _screencopy_retry_at:
            try:
                cap = ScreencopyCapture(monitor, cursor)
                _screencopy_problem = None
                return cap
            except Exception as e:  # noqa: BLE001 - an older compositor, several outputs in one picture ...
                _screencopy_failed(e)
        return WaylandCapture(monitor, cursor)
    if s == "fb":
        return FbCapture(monitor)
    raise RuntimeError("no screen: no Wayland, X11 or framebuffer")


# ---------------------------------------------------------------- the pointer's position

class _XPointer:
    """XQueryPointer through Xlib, on the capture thread only."""

    def __init__(self):
        self._x = None
        self._dpy = None
        self._display = None

    def pos(self):
        display = os.environ.get("DISPLAY")
        if display != self._display:
            self._open(display)
        if not self._dpy:
            return None
        root, child = ctypes.c_ulong(), ctypes.c_ulong()
        rx, ry, wx, wy = ctypes.c_int(), ctypes.c_int(), ctypes.c_int(), ctypes.c_int()
        mask = ctypes.c_uint()
        x = self._x
        if not x.XQueryPointer(self._dpy, x.XDefaultRootWindow(self._dpy), ctypes.byref(root), ctypes.byref(child),
                               ctypes.byref(rx), ctypes.byref(ry), ctypes.byref(wx), ctypes.byref(wy),
                               ctypes.byref(mask)):
            return None
        return rx.value, ry.value

    def _open(self, display):
        if self._x is None:
            lib = ctypes.util.find_library("X11")
            if not lib:
                self._display = display
                return
            x = self._x = ctypes.CDLL(lib)
            x.XOpenDisplay.restype = ctypes.c_void_p
            x.XOpenDisplay.argtypes = [ctypes.c_char_p]
            x.XCloseDisplay.argtypes = [ctypes.c_void_p]
            x.XDefaultRootWindow.restype = ctypes.c_ulong
            x.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
            x.XQueryPointer.argtypes = [ctypes.c_void_p, ctypes.c_ulong] + [ctypes.c_void_p] * 7
        if self._dpy:
            self._x.XCloseDisplay(self._dpy)
        self._dpy = self._x.XOpenDisplay(display.encode()) if display else None
        self._display = display


_xpointer = _XPointer()


def cursor_pos():
    """The pointer in desktop pixels: asked from X; on the framebuffer, where uinput last put it.

    None on Wayland: a client cannot ask where the pointer is, and where uinput last put it is
    wrong once a real mouse moves it (and unknown until the first tap). grim -c draws the real
    pointer into the picture instead."""
    s = current_session()
    if s == "x11":
        try:
            return _xpointer.pos()
        except Exception:  # noqa: BLE001 - no Xlib: no pointer drawn
            return None
    if s == "wayland":
        return None
    return _pointer_at


_pointer_at = None


# ---------------------------------------------------------------- uinput

EV_SYN, EV_KEY, EV_REL, EV_ABS = 0, 1, 2, 3
SYN_REPORT = 0
REL_HWHEEL, REL_WHEEL = 0x06, 0x08
ABS_X, ABS_Y = 0x00, 0x01
BTN = {"left": 0x110, "right": 0x111, "middle": 0x112}
BUS_VIRTUAL = 0x06
ABS_MAX = 32767


def _iow(nr, size):
    return (1 << 30) | (size << 16) | (ord("U") << 8) | nr


UI_DEV_CREATE = 0x5501
UI_DEV_DESTROY = 0x5502
UI_DEV_SETUP = _iow(3, 92)    # struct uinput_setup
UI_ABS_SETUP = _iow(4, 28)    # struct uinput_abs_setup
UI_SET_EVBIT = _iow(100, 4)
UI_SET_KEYBIT = _iow(101, 4)
UI_SET_RELBIT = _iow(102, 4)
UI_SET_ABSBIT = _iow(103, 4)
EVENT = struct.Struct("@llHHi")  # struct input_event: the time (the kernel fills it), type, code, value

# Linux key codes for the key names server.py knows (the same names as its Windows VK table).
KEY = {
    "esc": 1, "backspace": 14, "tab": 15, "enter": 28, "ctrl": 29, "shift": 42, "alt": 56, "space": 57,
    "home": 102, "up": 103, "pageup": 104, "left": 105, "right": 106, "end": 107, "down": 108,
    "pagedown": 109, "insert": 110, "delete": 111, "win": 125, "apps": 127,
    **{f"f{i}": 58 + i for i in range(1, 11)}, "f11": 87, "f12": 88,
    **dict(zip("1234567890", range(2, 12))),
    **dict(zip("qwertyuiop", range(16, 26))), **dict(zip("asdfghjkl", range(30, 39))),
    **dict(zip("zxcvbnm", range(44, 51))),
}
# ASCII as keys of the US layout: (key, shift).
_PUNCT = {"-": 12, "=": 13, "[": 26, "]": 27, ";": 39, "'": 40, "`": 41, "\\": 43, ",": 51, ".": 52, "/": 53}
_SHIFTED = dict(zip('!@#$%^&*()_+{}:"~|<>?', [2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 26, 27, 39, 40, 41, 43, 51, 52, 53]))
ASCII_KEYS = {
    " ": (57, False), "\n": (28, False), "\t": (15, False),
    **{c: (KEY[c], False) for c in "abcdefghijklmnopqrstuvwxyz0123456789"},
    **{c.upper(): (KEY[c], True) for c in "abcdefghijklmnopqrstuvwxyz"},
    **{c: (k, False) for c, k in _PUNCT.items()},
    **{c: (k, True) for c, k in _SHIFTED.items()},
}


class _UinputDevice:
    def __init__(self, name, product, keys=(), rels=(), absolute=()):
        self.fd = os.open(UINPUT, os.O_WRONLY | os.O_NONBLOCK)
        try:
            for bit, setbit, codes in ((EV_KEY, UI_SET_KEYBIT, keys), (EV_REL, UI_SET_RELBIT, rels),
                                       (EV_ABS, UI_SET_ABSBIT, absolute)):
                if codes:
                    fcntl.ioctl(self.fd, UI_SET_EVBIT, bit)
                    for code in codes:
                        fcntl.ioctl(self.fd, setbit, code)
            for code in absolute:
                fcntl.ioctl(self.fd, UI_ABS_SETUP, struct.pack("=H2x6i", code, 0, 0, ABS_MAX, 0, 0, 0))
            fcntl.ioctl(self.fd, UI_DEV_SETUP, struct.pack("=4H80sI", BUS_VIRTUAL, 0x5353, product, 1,
                                                           name.encode(), 0))
            fcntl.ioctl(self.fd, UI_DEV_CREATE)
        except Exception:
            os.close(self.fd)
            raise

    def send(self, events):
        """events: (type, code, value); each one is followed by a report, as a real device does."""
        data = b"".join(EVENT.pack(0, 0, t, c, v) + EVENT.pack(0, 0, EV_SYN, SYN_REPORT, 0)
                        for t, c, v in events)
        os.write(self.fd, data)


class Uinput:
    """A virtual absolute mouse (like a VM's tablet) and a keyboard."""

    def __init__(self):
        # Two devices: one with both keys and axes may be taken for a joystick.
        self.mouse = _UinputDevice("ScreenSender pointer", 1, keys=list(BTN.values()),
                                   rels=[REL_WHEEL, REL_HWHEEL], absolute=[ABS_X, ABS_Y])
        self.keyboard = _UinputDevice("ScreenSender keyboard", 2, keys=range(1, 249))
        self._abs = (None, None)
        time.sleep(0.5)  # the desktop needs a moment to pick the new devices up

    def move(self, x, y):
        global _pointer_at
        lay = _layout
        ax = round((x - lay["left"]) * ABS_MAX / max(1, lay["width"] - 1))
        ay = round((y - lay["top"]) * ABS_MAX / max(1, lay["height"] - 1))
        ax, ay = min(max(ax, 0), ABS_MAX), min(max(ay, 0), ABS_MAX)
        events = []
        # The kernel drops a value equal to the last one, so after the real mouse moved the
        # pointer would stay where it is: a step aside first makes the move arrive.
        if ax == self._abs[0]:
            events.append((EV_ABS, ABS_X, ax - 1 if ax else 1))
        if ay == self._abs[1]:
            events.append((EV_ABS, ABS_Y, ay - 1 if ay else 1))
        events += [(EV_ABS, ABS_X, ax), (EV_ABS, ABS_Y, ay)]
        self.mouse.send(events)
        self._abs = (ax, ay)
        _pointer_at = (int(x), int(y))

    def button(self, name, down):
        self.mouse.send([(EV_KEY, BTN[name], int(down))])

    def wheel(self, dy, dx):
        self.mouse.send(([(EV_REL, REL_WHEEL, dy)] if dy else []) + ([(EV_REL, REL_HWHEEL, dx)] if dx else []))

    def keys(self, steps):
        """steps: (key name, down)."""
        self.keyboard.send([(EV_KEY, KEY[name], int(down)) for name, down in steps])

    def type_ascii(self, text):
        events, skipped = [], 0
        for ch in text.replace("\r\n", "\n"):
            if ch not in ASCII_KEYS:
                skipped += 1
                continue
            code, shift = ASCII_KEYS[ch]
            if shift:
                events.append((EV_KEY, KEY["shift"], 1))
            events += [(EV_KEY, code, 1), (EV_KEY, code, 0)]
            if shift:
                events.append((EV_KEY, KEY["shift"], 0))
        if events:
            self.keyboard.send(events)
        if skipped:
            raise RuntimeError(f"{skipped} characters not typed: only ASCII without wtype or xdotool")


# ---------------------------------------------------------------- xdotool (X11 without uinput)

XKEYSYM = {
    "ctrl": "Control_L", "alt": "Alt_L", "shift": "Shift_L", "win": "Super_L", "backspace": "BackSpace",
    "tab": "Tab", "enter": "Return", "esc": "Escape", "space": "space", "pageup": "Prior", "pagedown": "Next",
    "end": "End", "home": "Home", "left": "Left", "up": "Up", "right": "Right", "down": "Down",
    "insert": "Insert", "delete": "Delete", "apps": "Menu",
    **{f"f{i}": f"F{i}" for i in range(1, 13)}, **{c: c for c in "abcdefghijklmnopqrstuvwxyz0123456789"},
}


class Xdotool:
    XBUTTON = {"left": "1", "middle": "2", "right": "3"}

    def move(self, x, y):
        _run(["xdotool", "mousemove", "--", str(int(x)), str(int(y))])

    def button(self, name, down):
        _run(["xdotool", "mousedown" if down else "mouseup", self.XBUTTON[name]])

    def wheel(self, dy, dx):
        for n, (pos, neg) in ((dy, ("4", "5")), (dx, ("7", "6"))):
            if n:
                _run(["xdotool", "click", "--repeat", str(abs(n)), "--delay", "10", pos if n > 0 else neg])

    def keys(self, steps):
        cmd = ["xdotool"]
        for name, down in steps:
            cmd += ["keydown" if down else "keyup", XKEYSYM[name]]
        _run(cmd)


class Wtype:
    """Keys on Wayland without uinput. A modifier is let go when wtype exits, so it holds only
    within one call: Ctrl+V works, Shift+click does not."""

    MODS = {"ctrl": "ctrl", "alt": "alt", "shift": "shift", "win": "logo"}

    def keys(self, steps):
        cmd = ["wtype"]
        for name, down in steps:
            if name in self.MODS:
                cmd += ["-M" if down else "-m", self.MODS[name]]
            else:
                cmd += ["-P" if down else "-p", XKEYSYM[name]]
        _run(cmd)


# ---------------------------------------------------------------- what server.py uses

class Input:
    """Picks uinput when it can be opened, else xdotool on X11 (all input) or wtype on Wayland (keys)."""

    def __init__(self):
        self.uinput = None
        self.problem = None
        try:
            self.uinput = Uinput()
        except OSError as e:
            self.problem = (f"no access to {UINPUT} ({e.strerror}): run deploy/install.sh"
                            if e.errno in (13, 2) else f"{UINPUT}: {e}")
        except Exception as e:  # noqa: BLE001
            self.problem = f"{UINPUT}: {e}"

    def ready(self):
        """Some input works; without uinput on Wayland only keys do, and clicks get an error."""
        s = current_session()
        return bool(self.uinput or (s == "x11" and _tool("xdotool")) or (s == "wayland" and _tool("wtype")))

    def backend(self):
        if self.uinput:
            return self.uinput
        if current_session() == "x11" and _tool("xdotool"):
            return Xdotool()
        raise RuntimeError(self.problem or "no input on this screen")

    def key_backend(self):
        if not self.uinput and current_session() == "wayland" and _tool("wtype"):
            return Wtype()
        return self.backend()


class Pointer:
    """move, button, wheel for server.Mouse."""

    def __init__(self, inp):
        self.inp = inp

    def move(self, x, y):
        self.inp.backend().move(x, y)

    def button(self, name, down):
        self.inp.backend().button(name, down)

    def wheel(self, dy, dx):
        self.inp.backend().wheel(dy, dx)


class Keyboard:
    """The same calls as server.Keyboard on Windows."""

    def __init__(self, inp):
        self.inp = inp
        self._lock = threading.Lock()

    def type_text(self, text):
        text = text.replace("\r\n", "\n")
        s = current_session()
        with self._lock:
            if s == "wayland" and _tool("wtype"):
                # Line by line: wtype types a line break as a character, not as Enter.
                for i, line in enumerate(text.split("\n")):
                    if i:
                        self.inp.key_backend().keys([("enter", True), ("enter", False)])
                    if line:
                        _run(["wtype", "-"], line.encode(), timeout=60)
            elif s == "x11" and _tool("xdotool"):
                # A character missing from the layout goes through a key xdotool remaps for it;
                # with less than its default 12 ms between keys, such characters get lost.
                _run(["xdotool", "type", "--delay", "12", "--file", "-"], text.encode(), timeout=120)
            elif self.inp.uinput:
                self.inp.uinput.type_ascii(text)
            else:
                raise RuntimeError(self.inp.problem or "no keyboard on this screen")

    def hold(self, mods, up=False):
        names = [m for m in ("ctrl", "alt", "shift", "win") if m in mods]
        if names:
            with self._lock:
                self.inp.key_backend().keys([(m, not up) for m in (reversed(names) if up else names)])

    def press(self, key, mods=(), repeat=1):
        names = [m for m in ("ctrl", "alt", "shift", "win") if m in mods]
        steps = [(m, True) for m in names]
        for _ in range(repeat):
            steps += [(key, True), (key, False)]
        steps += [(m, False) for m in reversed(names)]
        with self._lock:
            self.inp.key_backend().keys(steps)


class Clipboard:
    def set_text(self, text):
        """wl-copy or xclip; RuntimeError without either (the framebuffer has no clipboard)."""
        s = current_session()
        if s == "wayland" and _tool("wl-copy"):
            cmd = ["wl-copy"]
        elif s == "x11" and _tool("xclip"):
            cmd = ["xclip", "-selection", "clipboard", "-in"]
        else:
            raise RuntimeError("no clipboard here (wl-copy or xclip)")
        # Both stay in the background to serve the clipboard: no pipes to wait for, only stdin.
        r = subprocess.run(cmd, input=text.encode(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=TOOL_TIMEOUT)
        if r.returncode:
            raise RuntimeError(f"{cmd[0]} failed with code {r.returncode}")
