# SPDX-License-Identifier: GPL-3.0-or-later
"""Wayland proxy between an instance's hwcomposer (HWC) and the real compositor.

It gives every instance window an identity and a frame:

* **Labels**: ``xdg_toplevel.set_title/set_app_id`` become "Palemu · <name>"
  and "palemu.<id>[.<pkg>]", so each instance is its own app in the dock.
* **Zoom**: Android keeps rendering at its resolution while the window is shown
  smaller or larger. The HWC's own viewport/subsurface/geometry requests are
  scaled and input coordinates are scaled back. The HWC scale is normalised
  to 1 (``wl_output.scale`` and fractional scale are rewritten), and configure
  sizes are hidden from it (any real size triggers an Android display hotplug).
  A device sized 0x0 (match the display) is the one exception: it gets one sized
  configure whenever its window's monitor changes mode (follow_display).
* **Frame** (full-UI window only): a title bar (move, minimize, close), an
  attached side toolbar (Settings, Restart, Back, Home, Recents, volume, screenshot,
  Install APK, fullscreen) with tooltips, and an invisible resize border. These are proxy-owned
  subsurfaces; events for them are never forwarded to the HWC, which aborts on
  unknown object ids.
* **Clipboard**: the HWC reads a new selection on its only Wayland thread, blocking
  until the owner has sent it, so a slow owner (or the HWC itself, after a copy in
  Android) would stall it. The proxy fetches the text itself and answers the HWC's
  reads (see Clip).
* **Pings**: answered by the proxy, never the HWC: a frozen or busy Android would
  leave them unanswered and the desktop would call the window not responding.
* **APK drops**: files dragged onto the window are taken over from the HWC (it has no
  use for them); the APKs and XAPKs among them are reported for installing.

Toolbar keys are delivered as synthetic ``wl_keyboard.key`` events (the HWC
forwards evdev codes and needs no focus; codes >= 239 are dropped, hence
Alt+Tab for Recents).

Run as a separate process (no gbinder here):
  python3 -m palemu.session.proxy --listen SOCK --upstream SOCK --id ID --name NAME \\
      [--width W --height H --zoom auto|PCT --theme dark|light --close-action stop|freeze|none]
Events are written to stdout, one per line: "ready", "close", "zoom <pct>", "action <name>",
"install <path>". Android's display rotation (0-3) is read from stdin, one per line: the picture
and the window turn with it (wl_surface.set_buffer_transform), input is turned back.
"""
import argparse
import array
import collections
import gc
import math
import mmap
import os
import select
import selectors
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.parse

from .. import frame as fr
from .. import gbm
from .. import wlschema
from ..wlproto import (HEADER, MAX_MSG, ProtocolError, Reader, msg)
from .. import wlproto as P

MAX_FDS_PER_MSG = 28        # libwayland's MAX_FDS_OUT; receivers truncate beyond this
RECV_SIZE = 65536
HIGH_WATER = 4 * 1024 * 1024
FULL_UI_APP_ID = "Waydroid"
OWN_DMABUF_NAME = 0xfff00000  # registry name of the zwp_linux_dmabuf_v1 we serve ourselves (Session.own_dmabuf)
# Pinch zoom (Session.pinch_by): two fingers of our own on the HWC's wl_touch. The HWC indexes its
# touch arrays by id, so they take small ids a touchscreen's first fingers leave free
PINCH_IDS = (8, 9)
PINCH_STEP_S = 0.016        # a motion per frame: games read touches once per frame
PINCH_IDLE_S = 0.2          # fingers lift once the wheel has been still this long
WHEEL_PINCH_PER_UNIT = 0.0093   # one wheel notch (15 units) pinches by about 15%
MOD_CONTROL = 4             # xkb's Control in wl_keyboard.modifiers
POINTER_AXIS_EVENTS = (4, 6, 7, 8, 9, 10)   # axis, axis_source, _stop, _discrete, _value120, _relative_direction
MY_ID_BASE = 0xfe000000      # proxy-created objects in client space (mapped to real ids by Translator)
FULL_DAMAGE = 0x7fffffff
GRIP_KINDS = ("grip_left", "grip_bottom")   # our resize strips inside the picture's edges
ZOOM_MIN, ZOOM_MAX = 0.25, 2.0
PANEL_ALLOWANCE = 64          # room for a desktop panel when fitting to the screen
# Clipboard text the HWC reads, in its order of preference
CLIP_TYPES = ("text/plain;charset=utf-8", "UTF8_STRING", "text/plain", "TEXT", "STRING")
CLIP_WAIT = 1.0               # longest the HWC waits on a slow clipboard owner (GNOME pings time out at 5 s)
CLIP_MAX = 1 << 20            # more text than this is not passed to Android
# An owner that sends nothing for this long is stuck: its reader gives up. Far above CLIP_WAIT, so a
# slow owner still finishes in time for the next paste.
CLIP_IDLE = 30
# Nested (an X11 desktop): Weston keeps a clipboard of its own, so the proxy takes the HWC's text to
# X11's and answers the HWC's reads from it
X11_COPY = ("xclip", "-selection", "clipboard", "-in", "-target", "UTF8_STRING")
X11_PASTE = ("xclip", "-selection", "clipboard", "-out", "-target", "UTF8_STRING")
URI_LIST = "text/uri-list"    # what file managers offer when files are dragged


def apk_paths(uri_list):
    """Local .apk and .xapk paths in a dropped text/uri-list."""
    paths = []
    for line in uri_list.decode("utf-8", "replace").splitlines():
        u = urllib.parse.urlsplit(line.strip())
        path = urllib.parse.unquote(u.path)
        if (u.scheme == "file" and u.netloc in ("", "localhost") and path.lower().endswith((".apk", ".xapk"))
                and "\n" not in path and "\r" not in path):
            paths.append(path)
    return paths


def rotate(x, y, w, h, t):
    """Point (x, y) of a w x h frame, in that frame turned t * 90 degrees clockwise: what the
    compositor does to a buffer with wl_output transform t (0-3)."""
    return ((x, y), (h - y, x), (w - x, h - y), (y, w - x))[t & 3]


def rotate_rect(x, y, rw, rh, w, h, t):
    (ax, ay), (bx, by) = rotate(x, y, w, h, t), rotate(x + rw, y + rh, w, h, t)
    return min(ax, bx), min(ay, by), abs(bx - ax), abs(by - ay)


def read_string(payload, off):
    r = Reader(payload)
    r.off = off
    s = r.s()
    return s, r.off


def encode_string(s):
    return P._enc("s", s)


def build_message(obj, opcode, payload):
    size = HEADER.size + len(payload)
    if size > MAX_MSG:
        raise ProtocolError("message too large")
    return HEADER.pack(obj, (size << 16) | opcode) + payload


# -- stream plumbing ----------------------------------------------------------------



# -- object id translation -----------------------------------------------------------

SERVER_ID_START = 0xff000000
HIDDEN = ()      # Translator.event result for a deliberately hidden global
TRACE = os.environ.get("PALEMU_PROXY_TRACE") == "1"
FAIL_LIMIT, FAIL_WINDOW = 3, 60.0          # protocol errors that start a backoff (Proxy.connection_failed)
BACKOFF_START, BACKOFF_MAX = 15.0, 300.0
# (direction, interface, id, opcode, length) of the last messages, dumped with any error: formatted
# only then, as every message goes through here
RECENT = collections.deque(maxlen=300)
LOG_PATH = None
LOG_ERRORS_MAX = 50       # tracebacks logged per process: a handler failing on every message fills no disk
errors_seen = 0


def recent_lines():
    return ["  {} {}@{}.{} len={}".format(*r) for r in RECENT]


def log_error(what, always=False):
    """Append a traceback and the recent message history to the proxy log (the first LOG_ERRORS_MAX)."""
    global errors_seen
    import traceback
    errors_seen += 1
    if errors_seen > LOG_ERRORS_MAX and not always:
        return
    text = "{} {}\n{}recent messages (oldest first):\n{}\n\n".format(
        time.strftime("%Y-%m-%d %H:%M:%S"), what, traceback.format_exc(), "\n".join(recent_lines()))
    if errors_seen == LOG_ERRORS_MAX:
        text += "(further errors are only counted, see the state dump)\n\n"
    sys.stderr.write("proxy: " + what + "\n")
    if LOG_PATH:
        try:
            with open(LOG_PATH, "a") as f:
                f.write(text)
        except OSError:
            pass


def trace(direction, obj, op, iface, note=""):
    if TRACE:
        sys.stderr.write("{} {}@{}.{} {}\n".format(direction, iface or "?", obj, op, note))


# Connections whose window has keyboard focus. The session gates Android's reads of the host
# clipboard on any of them having it: tracked per connection, so a connection that closes while
# focused (the HWC restarting) can't leave the window marked focused.
FOCUSED = set()
