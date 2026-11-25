# SPDX-License-Identifier: GPL-3.0-or-later
"""The device's virtual location: the session moves it (geo.Mover) and tells the daemon where it
is (SetLocation: Android's test gps provider, seen by apps as a mock location).

Commands come as `location ...` lines (location.py) from the window's control socket, and walking
as `walk EAST NORTH RUN` from the proxy (a walk control's keys or pad stick). While it moves the
mover steps ten times a second and Android hears of it once a second, as from a real GPS; standing,
every few seconds, so apps never think it stale. What it is doing goes to location-state for the
Location window and the command line, and what it was set to is kept for the next start.
"""
import logging
import math
import os
import time

import dbus
from gi.repository import GLib

from .. import geo, location, paths

log = logging.getLogger("palemu.session")

STEP_MS = 100               # stepping while it moves
IDLE_STEP_MS = 1000         # and while it stands (the GPS wander goes on)
SEND_S = 1.0                # Android hears of a moving location this often
IDLE_SEND_S = 5.0           # and of a standing one


class LocationMixin:
    def location_init(self) -> None:
        self.mover = None               # a geo.Mover while the location is on
        self.loc_preset = "walk"
        self.loc_timer = None
        self.loc_interval = 0
        self.loc_last_step = 0.0
        self.loc_last_send = 0.0
        self.loc_pending = False        # a SetLocation is on its way
        self.loc_told_error = False
        self.loc_saved = location.load_saved(self.iid)

    # -- commands -----------------------------------------------------------------------------

    def location_command(self, words: list) -> None:
        try:
            self._location_command(words)
        except ValueError as e:
            log.warning("location %s: %s", " ".join(words), e)
            return
        self._loc_changed()

    def _location_command(self, words: list) -> None:
        cmd, args = (words[0], words[1:]) if words else ("", [])
        if cmd == "on":
            if self.mover is None:
                start = self._loc_start()
                if start is None:
                    raise ValueError("no place yet: set one first")
                self._loc_on(start)
        elif cmd == "set" and len(args) == 1:
            point = location.parse_point(args[0])
            if self.mover is None:
                self._loc_on(point)
            else:
                self.mover.jump(*point)
            self.loc_last_send = 0.0        # Android hears at once
        elif cmd == "go" and args:
            mode = args.pop() if args[-1] in location.MODES else "once"
            points = [location.parse_point(a) for a in args]
            if not points:
                raise ValueError("go where?")
            if self.mover is None:
                self._loc_on(self._loc_start() or points[0])
            self.mover.go(points, mode)
        elif cmd == "speed" and len(args) == 1:
            self.loc_preset, mps = location.parse_speed(args[0])
            if self.mover:
                self.mover.set_speed(mps)
            self.loc_saved.update(preset=self.loc_preset, speed=mps)
        elif cmd == "natural" and args in (["0"], ["1"]):
            self.loc_saved["natural"] = args == ["1"]
            if self.mover:
                self.mover.natural = args == ["1"]
        elif cmd == "stick" and len(args) == 2:
            east, north = (float(a) for a in args)
            if not (math.isfinite(east) and math.isfinite(north)):
                raise ValueError("a stick is two numbers")
            if self.mover:
                self.mover.set_stick(max(-1.0, min(1.0, east)), max(-1.0, min(1.0, north)))
        elif cmd in ("pause", "resume") and self.mover:
            self.mover.paused = cmd == "pause"
        elif cmd == "stop" and self.mover:
            self.mover.stop()
        elif cmd == "off":
            self.location_off()
        elif cmd not in ("pause", "resume", "stop"):
            raise ValueError("unknown command")

    def _loc_start(self):
        """Where the device is when its location comes on: where it was last, else the user's home
        place (location.home_place), else None."""
        s = self.loc_saved
        try:
            if "lat" in s:
                return location.parse_point("{},{}".format(s["lat"], s["lon"]))
        except ValueError:
            pass
        home = location.home_place()
        return (home["lat"], home["lon"]) if home else None

    def location_walk(self, words: list) -> None:
        """The proxy's `walk EAST NORTH RUN`: a walk control's keys or stick."""
        if self.mover is None or len(words) != 3:
            return
        try:
            east, north = float(words[0]), float(words[1])
        except ValueError:
            return
        if math.isfinite(east) and math.isfinite(north):
            self.mover.set_stick(max(-1.0, min(1.0, east)), max(-1.0, min(1.0, north)), words[2] == "1")
            self._loc_changed()

    def location_resume(self) -> None:
        """Android is up: back where it was, if the location was on."""
        if self.loc_saved.get("on") and "lat" in self.loc_saved:
            if self.mover is None:
                try:
                    self._loc_on((float(self.loc_saved["lat"]), float(self.loc_saved["lon"])))
                except (TypeError, ValueError):
                    return
            self.loc_last_send = 0.0
            self._loc_changed()

    def location_off(self) -> None:
        if self.mover is None:
            return
        self._loc_save(on=False)
        self.mover = None
        if self.loc_timer:
            GLib.source_remove(self.loc_timer)
            self.loc_timer = None
        self.loc_interval = 0
        self._async("ClearLocation", self.iid)
        self._loc_write_state()

    def location_cleanup(self) -> None:
        """The session ends: the place is kept for the next start, and location-state goes (it
        says what a running device does)."""
        if self.mover:
            self._loc_save(on=True)
        try:
            os.unlink(os.path.join(paths.user_runtime_dir(self.iid), location.STATE))
        except OSError:
            pass

    # -- running ------------------------------------------------------------------------------

    def _loc_on(self, point: tuple) -> None:
        s = self.loc_saved
        self.mover = geo.Mover(*point)
        try:
            self.loc_preset, mps = location.parse_speed(str(s.get("speed", s.get("preset", "walk"))))
            if s.get("preset") in geo.SPEEDS:
                self.loc_preset = s["preset"]
        except ValueError:
            self.loc_preset, mps = "walk", geo.SPEEDS["walk"]
        self.mover.set_speed(mps)
        self.mover.natural = s.get("natural", True) is not False
        self.loc_last_step = time.monotonic()
        self.loc_last_send = 0.0
        self.loc_told_error = False
        self._loc_save(on=True)

    def _loc_changed(self) -> None:
        """Something changed: step and tell at once if due, and step at the right pace."""
        if self.mover is None:
            self._loc_write_state()
            return
        self._loc_tick(rearm=False)
        self._loc_arm()

    def _loc_arm(self) -> None:
        want = STEP_MS if self.mover.moving else IDLE_STEP_MS
        if self.loc_timer and want == self.loc_interval:
            return
        if self.loc_timer:
            GLib.source_remove(self.loc_timer)
        self.loc_interval = want
        self.loc_timer = GLib.timeout_add(want, self._loc_tick)

    def _loc_tick(self, rearm: bool = True) -> bool:
        if self.mover is None:
            self.loc_timer = None
            return False
        now = time.monotonic()
        dt = min(2.0, max(0.0, now - self.loc_last_step))
        self.loc_last_step = now
        was_moving = self.mover.moving
        if dt > 0:
            self.mover.step(dt)
        if now - self.loc_last_send >= (SEND_S if was_moving or self.mover.moving else IDLE_SEND_S):
            self._loc_send(now)
        self._loc_write_state()
        if was_moving and not self.mover.moving:
            self._loc_save(on=True)         # arrived or let go: remember the place
        if rearm and self.loc_interval != (STEP_MS if self.mover.moving else IDLE_STEP_MS):
            self.loc_timer = None
            self._loc_arm()
            return False
        return True

    def _loc_send(self, now: float) -> None:
        if self.loc_pending or not getattr(self, "unlocked", False):
            return
        lat, lon, acc = self.mover.reported()
        self.loc_pending = True
        self.loc_last_send = now

        def done(*_):
            self.loc_pending = False

        def failed(e):
            self.loc_pending = False
            log.warning("SetLocation: %s", e)
            if not self.loc_told_error and "NotRunning" not in str(e):
                from .notices import notify
                self.loc_told_error = True
                notify("Couldn't set the location", e.get_dbus_message() if hasattr(e, "get_dbus_message")
                       else str(e), "dialog-error-symbolic")
        try:
            self.daemon.iface.SetLocation(self.iid, dbus.Double(lat), dbus.Double(lon), dbus.Double(acc),
                                          reply_handler=done, error_handler=failed, timeout=30)
        except dbus.DBusException as e:
            failed(e)

    # -- what it is doing ---------------------------------------------------------------------

    def _loc_save(self, on: bool) -> None:
        s = self.loc_saved
        s["on"] = on
        if self.mover:
            s["lat"], s["lon"] = round(self.mover.lat, 7), round(self.mover.lon, 7)
            s["preset"], s["speed"] = self.loc_preset, self.mover.base
            s["natural"] = self.mover.natural
        location.save(self.iid, s)

    def _loc_write_state(self) -> None:
        folder = paths.user_runtime_dir(self.iid)
        if not os.path.isdir(folder):
            return
        m = self.mover
        d = {"on": m is not None, "preset": self.loc_preset,
             "speed": m.base if m else self.loc_saved.get("speed", geo.SPEEDS["walk"]),
             "natural": m.natural if m else self.loc_saved.get("natural", True) is not False}
        if m:
            lat, lon, acc = m.reported()
            d.update(lat=round(lat, 7), lon=round(lon, 7), accuracy=acc, moving=m.moving,
                     now=round(m.speed, 2), heading=round(m.heading, 1), paused=m.paused, mode=m.mode,
                     route=[[round(a, 7), round(b, 7)] for a, b in m.route])
            if m.route:                 # how far is left, and how long at the speed set
                left = m.remaining()
                d.update(left=round(left, 1), eta=round(left / m.base, 1))
        elif "lat" in self.loc_saved:
            d.update(lat=self.loc_saved["lat"], lon=self.loc_saved["lon"])
        try:
            location.write_json(os.path.join(folder, location.STATE), d)
        except OSError:
            pass
