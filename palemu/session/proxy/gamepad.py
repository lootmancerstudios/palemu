# SPDX-License-Identifier: GPL-3.0-or-later
"""The host's gamepads, read while the device's window has the keyboard focus.

Wayland has no gamepads: a game's controller is an evdev device the user's session may read
(logind's uaccess hands joysticks to whoever sits at the seat). The proxy opens them only while
one of its windows has focus, so of several devices on the desktop only the one in front answers
the pad, and closes them again when focus goes. Pads come and go: they are looked for again on
focus and every few seconds while it lasts.

Events are reduced to what the controls use (pad.py): buttons by evdev code (the D-pad and the
triggers as buttons too), and the two sticks as positions from -1 to 1 past a dead zone.
"""
import errno
import fcntl
import os
import selectors
import struct
import time
from typing import Optional

from ... import controlmap as cm
from .common import log_error

INPUT_DIR = "/dev/input"
UDEV_DATA = "/run/udev/data"
RESCAN_S = 3.0              # how often pads are looked for while the window has focus
EVENT = struct.Struct("llHHi")          # struct input_event: timeval, type, code, value
ABSINFO = struct.Struct("6i")           # value, minimum, maximum, fuzz, flat, resolution
EV_KEY, EV_ABS = 1, 3
ABS_X, ABS_Y, ABS_Z, ABS_RX, ABS_RY, ABS_RZ = 0, 1, 2, 3, 4, 5
ABS_GAS, ABS_BRAKE, ABS_HAT0X, ABS_HAT0Y = 9, 10, 16, 17
STICKS = {ABS_X: (cm.CODES["ABS_LEFT_STICK"], 0), ABS_Y: (cm.CODES["ABS_LEFT_STICK"], 1),
          ABS_RX: (cm.CODES["ABS_RIGHT_STICK"], 0), ABS_RY: (cm.CODES["ABS_RIGHT_STICK"], 1)}
TRIGGERS = {ABS_Z: cm.CODES["BTN_TL2"], ABS_BRAKE: cm.CODES["BTN_TL2"],
            ABS_RZ: cm.CODES["BTN_TR2"], ABS_GAS: cm.CODES["BTN_TR2"]}
HATS = {ABS_HAT0X: (cm.CODES["BTN_DPAD_LEFT"], cm.CODES["BTN_DPAD_RIGHT"]),
        ABS_HAT0Y: (cm.CODES["BTN_DPAD_UP"], cm.CODES["BTN_DPAD_DOWN"])}
DEAD_ZONE = 0.15            # of a stick's half range: worn sticks rest off centre
TRIGGER_DOWN = 0.5          # how far a trigger is pulled to count as pressed
READ_EVENTS = 64


def eviocgabs(axis: int) -> int:
    """EVIOCGABS(axis): _IOR('E', 0x40 + axis, struct input_absinfo)."""
    return (2 << 30) | (ABSINFO.size << 16) | (ord("E") << 8) | (0x40 + axis)


def is_joystick(path: str) -> bool:
    """udev's verdict on an input device: ID_INPUT_JOYSTICK in its database entry."""
    try:
        rdev = os.stat(path).st_rdev
        with open(os.path.join(UDEV_DATA, "c{}:{}".format(os.major(rdev), os.minor(rdev)))) as f:
            return any(line.strip() == "E:ID_INPUT_JOYSTICK=1" for line in f)
    except OSError:
        return False


def joysticks() -> list:
    try:
        names = sorted(n for n in os.listdir(INPUT_DIR) if n.startswith("event"))
    except OSError:
        return []
    return [p for p in (os.path.join(INPUT_DIR, n) for n in names) if is_joystick(p)]


def unreadable_joysticks() -> list:
    """Pads the user can't read (palemu doctor)."""
    return [p for p in joysticks() if not os.access(p, os.R_OK)]


class Pad:
    """One open gamepad: turns its events into the controls' (on_input)."""

    def __init__(self, path: str, fd: int, on_input):
        self.path, self.fd, self.on_input = path, fd, on_input
        self.axes = {}               # abs code -> (centre, half range, dead zone share)
        self.sticks = {}             # stick code -> [x, y]
        self.held = set()            # trigger and D-pad codes down
        for axis in list(STICKS) + list(TRIGGERS) + list(HATS):
            try:
                _v, lo, hi, _fuzz, flat, _res = ABSINFO.unpack(fcntl.ioctl(fd, eviocgabs(axis), bytes(ABSINFO.size)))
            except OSError:
                continue
            half = (hi - lo) / 2 or 1
            self.axes[axis] = (lo + half if axis in STICKS else lo, half if axis in STICKS else (hi - lo) or 1,
                               max(DEAD_ZONE, flat / half))

    def on_event(self, _fileobj, _mask) -> None:
        try:
            data = os.read(self.fd, EVENT.size * READ_EVENTS)
        except BlockingIOError:
            return
        except OSError as e:
            if e.errno in (errno.ENODEV, errno.EIO):
                self.on_input("gone", self, None)     # unplugged
            return
        for off in range(0, len(data) - EVENT.size + 1, EVENT.size):
            _s, _us, kind, code, value = EVENT.unpack_from(data, off)
            try:
                self._event(kind, code, value)
            except Exception:  # noqa: BLE001  a pad's oddity must never cost the window
                log_error("error reading a gamepad")

    def _event(self, kind: int, code: int, value: int) -> None:
        if kind == EV_KEY and value in (0, 1):
            self._hold(code, value == 1)     # with the triggers' axes: a pad may send both
        elif kind == EV_ABS and code in STICKS and code in self.axes:
            stick, i = STICKS[code]
            centre, half, dead = self.axes[code]
            v = max(-1.0, min(1.0, (value - centre) / half))
            pos = self.sticks.setdefault(stick, [0.0, 0.0])
            pos[i] = 0.0 if abs(v) < dead else (v - dead * (1 if v > 0 else -1)) / (1 - dead)
            self.on_input("stick", stick, tuple(pos))
        elif kind == EV_ABS and code in TRIGGERS and code in self.axes:
            lo, span, _ = self.axes[code]
            self._hold(TRIGGERS[code], (value - lo) / span >= TRIGGER_DOWN)
        elif kind == EV_ABS and code in HATS:
            neg, pos = HATS[code]
            self._hold(neg, value < 0)
            self._hold(pos, value > 0)

    def _hold(self, code: int, down: bool) -> None:
        if down != (code in self.held):
            (self.held.add if down else self.held.discard)(code)
            self.on_input("button", code, down)

    def release_all(self) -> None:
        """What is held when the pad closes, let go."""
        for code in list(self.held):
            self._hold(code, False)
        for stick in list(self.sticks):
            self.sticks[stick] = [0.0, 0.0]
            self.on_input("stick", stick, (0.0, 0.0))


class Gamepads:
    """The pads a proxy has open: all of them while one of its windows has focus, none otherwise."""

    def __init__(self, sel: selectors.BaseSelector, on_input):
        self.sel, self.on_input = sel, on_input
        self.pads = {}               # path -> Pad
        self.active = False
        self.scan_due = None         # (monotonic time,) of the next look for new pads

    def set_active(self, on: bool) -> None:
        if on == self.active:
            return
        self.active = on
        if on:
            self.scan()
        else:
            for path in list(self.pads):
                self._close(path)
            self.scan_due = None

    def scan(self) -> None:
        found = set(joysticks())
        for path in set(self.pads) - found:
            self._close(path)
        for path in sorted(found - set(self.pads)):
            self._open(path)
        self.scan_due = (time.monotonic() + RESCAN_S,)

    def tick(self, now: float) -> None:
        if self.active and self.scan_due and now >= self.scan_due[0]:
            self.scan()

    def _open(self, path: str) -> Optional[Pad]:
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
        except OSError:
            return None                  # not the user's to read (palemu doctor says so)
        pad = self.pads[path] = Pad(path, fd, self._input)
        self.sel.register(fd, selectors.EVENT_READ, pad)
        return pad

    def _close(self, path: str) -> None:
        pad = self.pads.pop(path, None)
        if pad is None:
            return
        pad.release_all()
        try:
            self.sel.unregister(pad.fd)
        except (KeyError, ValueError):
            pass
        os.close(pad.fd)

    def _input(self, kind: str, code, value) -> None:
        if kind == "gone":
            self._close(code.path)
            return
        self.on_input(kind, code, value)
