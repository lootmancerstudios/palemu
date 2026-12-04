# SPDX-License-Identifier: GPL-3.0-or-later
"""What the agent's tools do to a device: built on the daemon, the window's control socket and adb.

Touches and keys go to the device's window over its control socket ("agent" lines, replayed like
input sync's leader by session/proxy/sync.py), so they are a finger on Android's screen as the
user's are, reach it while another window has the focus, and are kept by a macro recording.
Positions travel as fractions of the picture as shown, like the controls' and the macros'.
adb serves only fixed reads (the UI tree, logs) and typing text; the agent never gets a shell.
"""
import base64
import contextlib
import io
import json
import os
import re
import shlex
import subprocess
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Optional

from .. import paths, windowcontrol
from ..client import Daemon, DaemonError
from ..instance import ACTIVE
from .protocol import ToolError

ADB_PORT = 5555
ADB_TIMEOUT_S = 20
TAP_S = 0.05
LONG_PRESS_S = 0.8
SWIPE_STEP_S = 0.016
SCREEN_MAX = 1280                   # a screenshot's long side, unless asked otherwise
LOGCAT_MAX = 400
WINDOW_STATE = "window-state"       # session/proxy/server.py
APP_SWITCH = 580                    # KEYCODE_APP_SWITCH: the HWC drops it; the daemon writes it
KEYS = {"back": 158, "home": 172, "recents": APP_SWITCH, "enter": 28, "delete": 14, "backspace": 14,
        "tab": 15, "escape": 1, "space": 57, "up": 103, "down": 108, "left": 105, "right": 106,
        "volume_up": 115, "volume_down": 114, "menu": 139, "search": 217}
UI_TEXT_MAX = 120


@dataclass
class Shot:
    """The last screenshot's sizes: the device's own, and the one the agent was shown."""
    full: tuple
    shown: tuple


# -- the screen -------------------------------------------------------------------------------

def scale_png(png: bytes, max_side: int) -> tuple:
    """(png, (width, height)) no larger than max_side on its long side."""
    import cairo
    src = cairo.ImageSurface.create_from_png(io.BytesIO(png))
    w, h = src.get_width(), src.get_height()
    k = min(1.0, max_side / max(w, h))
    if k >= 1.0:
        return png, (w, h)
    tw, th = max(1, round(w * k)), max(1, round(h * k))
    dst = cairo.ImageSurface(cairo.FORMAT_ARGB32, tw, th)
    cr = cairo.Context(dst)
    cr.scale(tw / w, th / h)
    cr.set_source_surface(src, 0, 0)
    cr.get_source().set_filter(cairo.FILTER_GOOD)
    cr.paint()
    out = io.BytesIO()
    dst.write_to_png(out)
    return out.getvalue(), (tw, th)


BOUNDS_RE = re.compile(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]")


def ui_elements(xml_text: str) -> tuple:
    """(elements, screen size) of a uiautomator dump: the visible, useful elements as dicts with
    text, description, resource id, class, clickable, editable and bounds (device pixels: x1, y1,
    x2, y2); the screen is the root node's extent."""
    end = xml_text.rfind("</hierarchy>")
    start = xml_text.find("<?xml")
    if start < 0 or end < 0:
        start = xml_text.find("<hierarchy")
        if start < 0 or end < 0:
            raise ToolError("Android gave no UI tree (the screen may be changing; try again)")
    root = ET.fromstring(xml_text[start:end + len("</hierarchy>")])
    out, screen = [], (1, 1)
    for node in root.iter("node"):
        a = node.attrib
        m = BOUNDS_RE.fullmatch(a.get("bounds", ""))
        if not m:
            continue
        x1, y1, x2, y2 = (int(v) for v in m.groups())
        screen = (max(screen[0], x2), max(screen[1], y2))
        if x2 <= x1 or y2 <= y1:
            continue
        label = (a.get("text") or "").strip()
        desc = (a.get("content-desc") or "").strip()
        clickable = a.get("clickable") == "true" or a.get("long-clickable") == "true"
        editable = a.get("class", "").endswith("EditText")
        if not (label or desc or clickable or editable):
            continue                              # layout boxes: noise to the agent
        out.append({"text": label[:UI_TEXT_MAX], "description": desc[:UI_TEXT_MAX],
                    "id": a.get("resource-id", ""), "class": a.get("class", "").rsplit(".", 1)[-1],
                    "clickable": clickable, "editable": editable,
                    "checked": a.get("checked") == "true", "bounds": (x1, y1, x2, y2)})
    return out, screen


def ascii_input_text(s: str) -> str:
    """Text for `input text`, as one shell word: its spaces as %s, the rest quoted."""
    if not s or any(not (32 <= ord(c) < 127) for c in s):
        raise ToolError("type_text takes printable ASCII text for now (letters, digits, punctuation, spaces)")
    return shlex.quote(s.replace("%", "\\%").replace(" ", "%s"))


# -- a device ---------------------------------------------------------------------------------

class Devices:
    """The work behind the tools. Each device's last screenshot size is kept, so the agent can
    point in that picture's pixels."""

    def __init__(self, allowed: Optional[set] = None, daemon: Optional[Daemon] = None):
        self.allowed = allowed          # --devices: None = any with agent access
        self._daemon = daemon
        self.shots = {}                 # id -> Shot

    @property
    def daemon(self) -> Daemon:
        if self._daemon is None:
            try:
                self._daemon = Daemon()
            except Exception as e:  # noqa: BLE001  no system bus, no daemon
                raise ToolError("Palemu's daemon isn't reachable: {}".format(e)) from None
        return self._daemon

    def info(self, ref) -> dict:
        try:
            iid = self.daemon.resolve(str(ref))
            return self.daemon.get(iid)
        except DaemonError as e:
            raise ToolError(str(e)) from None

    def usable(self, ref, running: bool = True) -> dict:
        """A device the agent may use: open to agents (and to this server), and running."""
        info = self.info(ref)
        iid = info["id"]
        if self.allowed is not None and iid not in self.allowed:
            raise ToolError("device #{} isn't one this server was started for (--devices)".format(iid))
        if info.get("agent", "off") != "on":
            raise ToolError("device #{0} doesn't let AI agents use it. Its owner can turn that on in its "
                            "Settings, or with: palemu config {0} set agent on".format(iid))
        if running and info.get("state") not in ACTIVE:
            raise ToolError("device #{} isn't running: start_device first".format(iid))
        return info

    # -- seeing -------------------------------------------------------------------------------

    def screenshot(self, iid: str, max_side: int = SCREEN_MAX) -> tuple:
        """(base64 PNG, (width, height)) of the device's screen."""
        import dbus
        fd = os.memfd_create("palemu-mcp-shot", os.MFD_CLOEXEC)
        try:
            self.daemon.call("Screenshot", iid, dbus.types.UnixFd(fd), timeout=30)
            os.lseek(fd, 0, os.SEEK_SET)
            png = b""
            while chunk := os.read(fd, 1 << 20):
                png += chunk
        except DaemonError as e:
            raise ToolError("no screenshot: {}".format(e)) from None
        finally:
            os.close(fd)
        if not png.startswith(b"\x89PNG"):
            raise ToolError("Android gave no screenshot (it may be booting)")
        import cairo
        full = cairo.ImageSurface.create_from_png(io.BytesIO(png))
        scaled, shown = scale_png(png, max(160, min(max_side, 4096)))
        self.shots[iid] = Shot((full.get_width(), full.get_height()), shown)
        return base64.b64encode(scaled).decode(), shown

    def fraction(self, iid: str, x: float, y: float, unit: str) -> tuple:
        """A point the agent gave, as fractions of the picture."""
        if unit == "percent":
            fx, fy = x / 100, y / 100
        else:
            shot = self.shots.get(iid)
            if not shot:
                raise ToolError("take a screenshot first, so pixel positions mean something; or give "
                                "unit \"percent\"")
            fx, fy = x / shot.shown[0], y / shot.shown[1]
        if not (0 <= fx <= 1 and 0 <= fy <= 1):
            raise ToolError("({}, {}) is outside the screen".format(x, y))
        return fx, fy

    def ui_tree(self, iid: str, info: dict) -> list:
        """The screen's elements, each with its centre as fractions of the screen ("at"), and its
        bounds in the last screenshot's pixels (in the device's own without one)."""
        out = self.adb(info, ["exec-out", "uiautomator", "dump", "/dev/tty"]).decode("utf-8", "replace")
        elements, (sw, sh) = ui_elements(out)
        shot = self.shots.get(iid)
        kx, ky = (shot.shown[0] / sw, shot.shown[1] / sh) if shot else (1, 1)
        for i, e in enumerate(elements):
            x1, y1, x2, y2 = e["bounds"]
            e["index"] = i
            e["at"] = ((x1 + x2) / 2 / sw, (y1 + y2) / 2 / sh)
            e["bounds"] = (round(x1 * kx), round(y1 * ky), round(x2 * kx), round(y2 * ky))
        return elements

    def window_state(self, iid: str) -> dict:
        try:
            with open(os.path.join(paths.user_runtime_dir(iid), WINDOW_STATE)) as f:
                state = json.load(f)
            return state if isinstance(state, dict) else {}
        except (OSError, ValueError):
            return {}

    # -- acting -------------------------------------------------------------------------------

    def send(self, iid: str, line: str) -> None:
        if not windowcontrol.send(iid, line):
            raise ToolError("device #{}'s window isn't open: start_device opens it".format(iid))

    def touch(self, iid: str, path: list, finger: str = "a", hold_s: float = TAP_S) -> None:
        """A finger down at path[0], moved through the rest, held, then lifted."""
        fx, fy = path[0]
        self.send(iid, "agent down {} {:.5f} {:.5f}".format(finger, fx, fy))
        for fx, fy in path[1:]:
            time.sleep(SWIPE_STEP_S)
            self.send(iid, "agent move {} {:.5f} {:.5f}".format(finger, fx, fy))
        time.sleep(hold_s)
        self.send(iid, "agent up " + finger)

    def pinch(self, iid: str, cx: float, cy: float, zoom_in: bool, steps: int = 12) -> None:
        near, far = 0.05, 0.25
        a, b = (near, far) if zoom_in else (far, near)
        for i in range(steps + 1):
            d = a + (b - a) * i / steps
            for finger, side in (("a", -1), ("b", 1)):
                op = "down" if i == 0 else "move"
                self.send(iid, "agent {} {} {:.5f} {:.5f}".format(op, finger, min(max(cx + side * d, 0), 1), cy))
            time.sleep(SWIPE_STEP_S)
        self.send(iid, "agent up a")
        self.send(iid, "agent up b")

    def key(self, iid: str, code: int) -> None:
        if code >= 239:                 # the HWC drops these: the daemon writes them to Android
            try:
                import dbus
                self.daemon.call("SendKey", iid, dbus.UInt32(code), timeout=10)
            except DaemonError as e:
                raise ToolError(str(e)) from None
            return
        self.send(iid, "agent key {} 1".format(code))
        time.sleep(TAP_S)
        self.send(iid, "agent key {} 0".format(code))

    def type_text(self, info: dict, s: str) -> None:
        self.adb(info, ["shell", "input", "text", ascii_input_text(s)])

    # -- adb, for reads and typing ------------------------------------------------------------

    def adb(self, info: dict, args: list) -> bytes:
        host = info.get("adb_host")
        if not host:
            raise ToolError("device #{} has no adb address yet (still booting?)".format(info["id"]))
        serial = "{}:{}".format(host, ADB_PORT)
        try:
            subprocess.run(["adb", "connect", serial], capture_output=True, timeout=ADB_TIMEOUT_S, check=False)
            r = subprocess.run(["adb", "-s", serial] + args, capture_output=True, timeout=ADB_TIMEOUT_S,
                               stdin=subprocess.DEVNULL, check=False)
        except FileNotFoundError:
            raise ToolError("adb isn't installed") from None
        except subprocess.TimeoutExpired:
            raise ToolError("Android didn't answer in time") from None
        if r.returncode != 0:
            raise ToolError("adb: " + (r.stderr or r.stdout).decode("utf-8", "replace").strip()[-300:])
        return r.stdout


@contextlib.contextmanager
def cli_errors():
    """The command line's helpers end with die(): their message becomes the tool's error."""
    err = io.StringIO()
    try:
        with contextlib.redirect_stderr(err):
            yield
    except SystemExit:
        raise ToolError(err.getvalue().strip().splitlines()[-1] if err.getvalue().strip() else "failed") from None
