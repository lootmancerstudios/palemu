# SPDX-License-Identifier: GPL-3.0-or-later
import json
import math
import os
import random
import shutil
import tempfile
import unittest
from unittest import mock

from palemu import controlmap as cm
from palemu import geo
from palemu import location as loc
from palemu.daemon import location as dloc
from palemu.session import wlproto as P
from tests.unit.test_controls import ControlsBase
from tests.unit.test_proxy import KBD

try:
    from palemu.gui import location as gl
    from gi.repository import Gdk, Gtk
    # GTK 4.20 and newer start without a screen too: a widget made then crashes
    DISPLAY = Gtk.init_check() and Gdk.Display.get_default() is not None
except (ImportError, ValueError):     # no GTK 4 / libadwaita typelibs (CI)
    gl, DISPLAY = None, False

TIMES_SQUARE = (40.758, -73.9855)
UP, LEFT, DOWN, RIGHT, SHIFT = 103, 105, 108, 106, 42


def run(m: geo.Mover, seconds: float, dt: float = 0.1) -> list:
    """(lat, lon, heading, speed) at each step."""
    out = []
    for _ in range(int(round(seconds / dt))):
        m.step(dt)
        out.append((m.lat, m.lon, m.heading, m.speed))
    return out


class GeoTest(unittest.TestCase):
    def mover(self, natural=False, seed=1):
        m = geo.Mover(*TIMES_SQUARE, rng=random.Random(seed))
        m.natural = natural
        return m

    def test_distances_and_offsets(self):
        a = geo.offset(*TIMES_SQUARE, 300.0, 400.0)
        self.assertAlmostEqual(geo.distance(*TIMES_SQUARE, *a), 500.0, delta=0.05)
        n, e = geo.delta(*TIMES_SQUARE, *a)
        self.assertAlmostEqual(geo.bearing(n, e), math.degrees(math.atan2(400, 300)), delta=0.01)
        # across the date line: a few metres, not the world round
        self.assertLess(geo.distance(0.0, 179.99995, 0.0, -179.99995), 12)
        self.assertEqual(geo.offset(0.0, 179.9999, 0.0, 100.0)[1] < 0, True)

    def test_walks_at_its_speed_and_stops_when_let_go(self):
        m = self.mover()
        m.set_stick(0.0, 1.0)
        run(m, 10)
        self.assertAlmostEqual(m.speed, geo.SPEEDS["walk"], delta=0.01)
        self.assertAlmostEqual(geo.distance(*TIMES_SQUARE, m.lat, m.lon), 13.7, delta=0.5)
        self.assertGreater(m.lat, TIMES_SQUARE[0])                    # north
        m.set_stick(0.0, 0.0)
        run(m, 1)
        self.assertEqual(m.speed, 0.0)
        self.assertFalse(m.moving)

    def test_running_and_a_half_pushed_stick(self):
        m = self.mover()
        m.set_stick(1.0, 0.0, run=True)
        run(m, 3)
        self.assertAlmostEqual(m.speed, 2 * geo.SPEEDS["walk"], delta=0.01)
        m.set_stick(0.5, 0.0)
        run(m, 3)
        self.assertAlmostEqual(m.speed, 0.5 * geo.SPEEDS["walk"], delta=0.01)

    def test_turns_are_curves_at_a_limited_rate(self):
        m = self.mover()
        m.set_speed(geo.SPEEDS["drive"])
        m.set_stick(0.0, 1.0)
        run(m, 8)
        self.assertAlmostEqual(m.heading, 0.0, delta=0.01)
        m.set_stick(1.0, 0.0)                                         # east, at once
        steps = run(m, 3)
        for (_a, _b, h1, s1), (_c, _d, h2, _s2) in zip(steps, steps[1:]):
            self.assertLessEqual(abs(geo.turn(h1, h2)), geo.turn_rate(s1) * 0.1 + 1e-6)
        self.assertAlmostEqual(m.heading, 90.0, delta=0.01)          # got there in the end

    def test_cars_take_a_while_to_speed_up(self):
        m = self.mover()
        m.set_speed(geo.SPEEDS["drive"])
        m.set_stick(0.0, 1.0)
        run(m, 1)
        self.assertLess(m.speed, 4.0)
        run(m, 5)
        self.assertAlmostEqual(m.speed, geo.SPEEDS["drive"], delta=0.01)

    def test_a_route_ends_on_its_last_point_slowing_at_corners(self):
        m = self.mover()
        a = geo.offset(*TIMES_SQUARE, 0.0, 60.0)
        b = geo.offset(*a, 60.0, 0.0)
        m.go([a, b])
        speeds, t = [], 0.0
        while m.moving and t < 300:
            m.step(0.1)
            t += 0.1
            speeds.append((geo.distance(m.lat, m.lon, *a), m.speed))
        self.assertAlmostEqual(t, 120 / geo.SPEEDS["walk"], delta=4)
        self.assertEqual((m.lat, m.lon), b)
        self.assertEqual(m.route, [])
        near = min(s for d, s in speeds if d < 2)
        self.assertLess(near, geo.SPEEDS["walk"] * 0.8)               # slowed for the right angle

    def test_loop_and_back_and_forth_go_on(self):
        a = geo.offset(*TIMES_SQUARE, 0.0, 30.0)
        b = geo.offset(*TIMES_SQUARE, 30.0, 30.0)
        for mode in ("loop", "bounce"):
            m = self.mover()
            m.go([a, b], mode)
            track = run(m, 200)
            self.assertTrue(m.moving, mode)
            self.assertTrue(m.route, mode)
            # all along, it stays on the route: within half its longest side (~42 m) of a corner
            corners = (TIMES_SQUARE, a, b)
            far = max(min(geo.distance(lat, lon, *c) for c in corners) for lat, lon, _h, _s in track)
            self.assertLess(far, 25, mode)

    def test_bounce_goes_back_the_way_it_came(self):
        a = geo.offset(*TIMES_SQUARE, 0.0, 40.0)
        b = geo.offset(*TIMES_SQUARE, 0.0, 80.0)
        m = self.mover()
        m.go([a, b], "bounce")
        while m.route and m.route[0] != b:
            m.step(0.1)
        while m.route and m.route[0] == b:
            m.step(0.1)
        self.assertEqual(m.route[0], a)                                # turned back toward a
        m.speed = 0

    def test_natural_wander_is_bounded_and_smooth(self):
        speeds = []
        m2 = self.mover(natural=True, seed=7)
        m2.set_stick(0.0, 1.0)
        for _ in range(600):
            m2.step(0.1)
            lat, lon, acc = m2.reported()
            self.assertLessEqual(geo.distance(lat, lon, m2.lat, m2.lon), math.hypot(4, 4) + 0.01)
            self.assertTrue(3.0 <= acc <= 8.0)
            speeds.append(m2.speed)
        late = speeds[100:]
        self.assertLess(max(late), geo.SPEEDS["walk"] * 1.09)
        self.assertGreater(min(late), geo.SPEEDS["walk"] * 0.91)
        self.assertGreater(max(late) - min(late), 0.01)               # it does vary
        # it glides: what the wander adds to the reported position moves far slower than a walk
        # (a random walk alone shook it at twice walking speed)
        prev = None
        m3 = self.mover(natural=True, seed=3)
        m3.set_stick(0.0, 1.0)
        for _ in range(1200):
            m3.step(0.1)
            r = m3.reported()
            off = geo.delta(m3.lat, m3.lon, r[0], r[1])
            if prev:
                self.assertLess(math.hypot(off[0] - prev[0], off[1] - prev[1]) / 0.1, 0.5)   # m/s
            prev = off

    def test_without_natural_reports_the_true_place(self):
        m = self.mover()
        m.set_stick(1.0, 0.0)
        run(m, 2)
        self.assertEqual(m.reported(), (m.lat, m.lon, 3.0))


class DaemonLocationTest(unittest.TestCase):
    def test_lines_only_from_checked_numbers(self):
        self.assertEqual(dloc.update_line(40.758, -73.9855, 4.5),
                         "cmd location providers set-test-provider-location gps --location "
                         "40.7580000,-73.9855000 --accuracy 4.5\n")
        for bad in ((91, 0, 5), (0, 181, 5), (float("nan"), 0, 5), (0, 0, 0.5), (0, float("inf"), 5),
                    ("1; reboot", 0, 5)):
            with self.assertRaises(dloc.LocationError):
                dloc.update_line(*bad)

    def test_one_shell_set_up_once_and_set_up_again_after_a_restart(self):
        runs, opened = [], []

        class Shell:
            def __init__(self, cmd, **kw):
                self.cmd, self.lines, self.dead = cmd, [], False
                self.stdin = self
                opened.append(self)

            def write(self, data):
                self.lines.append(data.decode())

            def flush(self):
                pass

            def close(self):
                pass

            def poll(self):
                return 0 if self.dead else None

            def wait(self, timeout=None):
                return 0

        with mock.patch.object(dloc, "run", lambda cmd, **kw: (runs.append(cmd), mock.Mock(returncode=0))[1]), \
                mock.patch.object(dloc.subprocess, "Popen", Shell):
            sh = dloc.Shells()
            sh.set("1", "plm-1", 1.0, 2.0, 5.0)
            sh.set("1", "plm-1", 1.5, 2.0, 5.0)
            self.assertEqual(len(runs), 1)                              # the provider set up once
            self.assertIn("-u", runs[0])
            self.assertEqual(runs[0][runs[0].index("-u") + 1], "2000")  # as the shell user
            self.assertIn("add-test-provider gps", runs[0][-1])
            self.assertEqual(len(opened), 1)
            self.assertEqual(len(opened[0].lines), 2)
            opened[0].dead = True                                       # Android restarted
            sh.set("1", "plm-1", 1.0, 2.0, 5.0)
            self.assertEqual((len(runs), len(opened)), (2, 2))
            sh.clear("1", "plm-1")
            self.assertIn("remove-test-provider gps", runs[-1][-1])
            self.assertEqual(sh.shells, {})

    def test_a_refused_provider_says_so(self):
        with mock.patch.object(dloc, "run", lambda cmd, **kw: mock.Mock(returncode=1, stderr="SecurityException",
                                                                       stdout="")):
            with self.assertRaises(dloc.CommandError) as e:
                dloc.Shells().set("1", "plm-1", 1.0, 2.0, 5.0)
        self.assertIn("SecurityException", str(e.exception))

    def test_the_daemons_fields_dont_shadow_dbus_properties(self):
        # dbus.service.Object has read-only properties (locations, connection): a field of the
        # same name makes the daemon fail at start
        import inspect
        import re

        import dbus.service

        from palemu.daemon import main
        fields = set(re.findall(r"self\.(\w+) =", inspect.getsource(main.Manager.__init__)))
        taken = {n for n in dir(dbus.service.Object) if isinstance(getattr(dbus.service.Object, n), property)}
        self.assertIn("location_shells", fields)
        self.assertEqual(fields & taken, set())


class LinesTest(unittest.TestCase):
    def test_points_and_speeds(self):
        self.assertEqual(loc.parse_point("40.758,-73.9855"), TIMES_SQUARE)
        self.assertEqual(loc.parse_point(" 40.758, -73.9855 "), TIMES_SQUARE)
        self.assertEqual(loc.parse_point("-33.8568 151.2153"), (-33.8568, 151.2153))
        for bad in ("north", "91,0", "0,200", "1,2,3", ""):
            with self.assertRaises(ValueError):
                loc.parse_point(bad)
        self.assertEqual(loc.parse_speed("Drive"), ("drive", 13.0))
        self.assertEqual(loc.parse_speed("2.5"), ("custom", 2.5))
        for bad in ("fly", "0.1", "100", "nan"):
            with self.assertRaises(ValueError):
                loc.parse_speed(bad)


class SessionLocationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        os.makedirs(os.path.join(self.tmp.name, "run", "palemu", "3"))
        env = mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": os.path.join(self.tmp.name, "run"),
                                           "XDG_CONFIG_HOME": os.path.join(self.tmp.name, "conf")})
        env.start()
        self.addCleanup(env.stop)
        self.clock = [1000.0]
        self.timers = {}
        from palemu.session import location as sl
        for name, fake in (("time.monotonic", lambda: self.clock[0]),
                           ("GLib.timeout_add", self._timeout_add),
                           ("GLib.source_remove", lambda t: self.timers.pop(t, None))):
            p = mock.patch.object(*self._target(sl, name), fake)
            p.start()
            self.addCleanup(p.stop)

    @staticmethod
    def _target(mod, dotted):
        obj, attr = dotted.split(".")
        return getattr(mod, obj), attr

    def _timeout_add(self, ms, cb):
        t = len(self.timers) + 100 + int(self.clock[0])
        self.timers[t] = (ms, cb)
        return t

    def session(self):
        from palemu.session.location import LocationMixin
        sets, calls = [], []

        class Iface:
            def SetLocation(self, iid, lat, lon, acc, reply_handler, error_handler, timeout):
                sets.append((float(lat), float(lon), float(acc)))
                reply_handler()

        s = type("S", (LocationMixin,), {})()
        s.iid, s.unlocked = "3", True
        s.daemon = mock.Mock(iface=Iface())
        s._async = lambda method, *a: calls.append(method)
        s.location_init()
        s.sets, s.calls = sets, calls
        return s

    def advance(self, s, seconds, step=0.1):
        for _ in range(int(round(seconds / step))):
            self.clock[0] += step
            for t, (_ms, cb) in list(self.timers.items()):
                if t in self.timers and s.loc_timer == t:
                    if cb() is False:
                        self.timers.pop(t, None)

    def state(self):
        return loc.read_state("3")

    def test_set_tells_android_at_once_and_then_every_few_seconds(self):
        s = self.session()
        s.location_command(["natural", "0"])
        s.location_command(["set", "40.758,-73.9855"])
        self.assertEqual(s.sets, [(40.758, -73.9855, 3.0)])
        self.assertEqual(self.state()["lat"], 40.758)
        self.assertTrue(self.state()["on"])
        self.advance(s, 4.0, step=1.0)
        self.assertEqual(len(s.sets), 1)                             # standing: every five seconds
        self.advance(s, 2.0, step=1.0)
        self.assertEqual(len(s.sets), 2)

    def test_going_somewhere_sends_once_a_second(self):
        s = self.session()
        s.location_command(["set", "40.758,-73.9855"])
        s.location_command(["go", loc.point_text(*geo.offset(*TIMES_SQUARE, 100.0, 0.0))])
        self.assertTrue(self.state()["moving"])
        self.assertAlmostEqual(self.state()["left"], 100.0, delta=1.0)
        self.assertAlmostEqual(self.state()["eta"], 100.0 / geo.SPEEDS["walk"], delta=1.5)
        n = len(s.sets)
        self.advance(s, 5.0)
        self.assertIn(len(s.sets) - n, (5, 6))
        self.assertGreater(s.sets[-1][0], 40.758)

    def test_walk_from_the_keys_and_off(self):
        s = self.session()
        s.location_walk(["0", "1", "0"])                             # off: nothing happens
        self.assertIsNone(s.mover)
        s.location_command(["set", "40.758,-73.9855"])
        s.location_walk(["1", "0", "1"])
        self.assertEqual(s.mover.stick, (1.0, 0.0))
        self.assertTrue(s.mover.run)
        s.location_command(["off"])
        self.assertIsNone(s.mover)
        self.assertEqual(s.calls, ["ClearLocation"])
        self.assertFalse(self.state()["on"])
        self.assertFalse(loc.load_saved("3")["on"])

    def test_it_comes_back_after_a_restart(self):
        s = self.session()
        s.location_command(["speed", "bike"])
        s.location_command(["set", "51.5,-0.12"])
        s.location_cleanup()
        self.assertIsNone(self.state())                              # nothing stale for a stopped device
        again = self.session()
        self.assertIsNone(again.mover)
        again.location_resume()
        self.assertEqual((again.mover.lat, again.mover.lon), (51.5, -0.12))
        self.assertEqual(again.mover.base, geo.SPEEDS["bike"])
        self.assertEqual(again.loc_preset, "bike")
        self.assertEqual(len(again.sets), 1)

    def test_a_device_that_has_been_nowhere_starts_at_home(self):
        s = self.session()
        s.location_command(["on"])
        self.assertIsNone(s.mover)                                   # no home, no place: stays off
        loc.add_place("Home", 49.9, -97.1)
        loc.set_home("Home")
        s.location_command(["natural", "0"])
        s.location_command(["on"])
        self.assertEqual((s.mover.lat, s.mover.lon), (49.9, -97.1))
        self.assertEqual(s.sets, [(49.9, -97.1, 3.0)])
        s.location_command(["set", "51.5,-0.12"])
        s.location_cleanup()
        again = self.session()                                       # it has a place of its own now
        again.location_command(["on"])
        self.assertEqual((again.mover.lat, again.mover.lon), (51.5, -0.12))

    def test_bad_lines_change_nothing(self):
        s = self.session()
        for words in (["set", "here"], ["go"], ["speed", "fly"], ["teleport"], ["stick", "nan", "0"], ["on"]):
            s.location_command(words)
        self.assertIsNone(s.mover)
        self.assertEqual(s.sets, [])


class WalkControlTest(ControlsBase):
    def walk(self, **kw):
        return cm.Control("walk", 0.9, 0.1, keys=[UP, LEFT, DOWN, RIGHT], key=SHIFT, r=0.06, **kw)

    def test_profile_round_trip(self):
        c = self.walk()
        d = c.to_json()
        self.assertEqual(d["run"], "KEY_LEFTSHIFT")
        self.assertEqual(cm.control_from_json(json.loads(json.dumps(d))).to_json(), d)
        with self.assertRaises(cm.ProfileError):
            cm.control_from_json({"type": "walk", "keys": ["KEY_UP"], "x": 0.5, "y": 0.5})

    def test_keys_tell_the_session_and_never_reach_android(self):
        h = self.h
        self.use(self.walk())
        out = self.key(UP, 1)
        self.assertEqual(h.events[-1], "walk 0 1 0")
        out += self.key(RIGHT, 1)
        self.assertEqual(h.events[-1], "walk 0.71 0.71 0")
        out += self.key(SHIFT, 1)
        self.assertEqual(h.events[-1], "walk 0.71 0.71 1")
        for k in (UP, RIGHT, SHIFT):
            out += self.key(k, 0)
        self.assertEqual(h.events[-1], "walk 0 0 0")
        self.assertNotIn(KBD, [o for o, op, p in out])                # no key reaches Android
        self.assertEqual(self.touches(out, P.WL_TOUCH_EV_DOWN), [])   # and it touches nothing

    def test_a_pad_stick_walks_north_up(self):
        h = self.h
        h.s.cfg.app = ""
        self.use(self.walk())
        h.s._focus(True)
        h.s.pad_input("stick", cm.CODES["ABS_LEFT_STICK"], (0.0, -1.0))     # pushed up
        self.assertEqual(h.events[-1], "walk 0 1 0")
        h.s.pad_input("stick", cm.CODES["ABS_LEFT_STICK"], (0.0, 0.0))
        self.assertEqual(h.events[-1], "walk 0 0 0")
        h.s._focus(False)

    def test_location_lines_pass_from_the_user_socket_only(self):
        from tests.unit.test_proxy import wp
        proxy = wp.Proxy("", "", self.h.s.cfg)
        proxy.conns = [mock.Mock(session=self.h.s)]
        sent = []
        proxy.emit = sent.append
        proxy.control_lines([b"location set 40.758,-73.9855", b"location set $(reboot)",
                             b"location go 1,2 3,4 loop"], user=True)
        proxy.control_lines([b"location off"], user=False)          # the session's pipe: not its own
        self.assertEqual(sent, ["location set 40.758,-73.9855", "location go 1,2 3,4 loop"])

class AgentToolsTest(unittest.TestCase):
    def test_set_travel_and_stop(self):
        from palemu.mcp import tools as mt
        from palemu.mcp.protocol import Server
        from tests.unit.test_mcp import devices
        d = devices()
        sent = []
        server = Server(mt.build(d))
        with mock.patch.object(d, "send", lambda iid, line: sent.append(line)):
            r = server.call("set_location", {"device": "1", "lat": 40.758, "lon": -73.9855})
            self.assertFalse(r.get("isError"))
            r = server.call("travel_to", {"device": "1", "lat": 40.76, "lon": -73.98, "via": [[40.759, -73.985]],
                                          "speed": "jog"})
            self.assertFalse(r.get("isError"))
            self.assertTrue(server.call("set_location", {"device": "1", "lat": 95, "lon": 0}).get("isError"))
            r = server.call("travel_to", {"device": "1", "lat": 1, "lon": 1, "speed": "fly"})
            self.assertTrue(r.get("isError"))
            server.call("stop_location", {"device": "1", "off": True})
        self.assertEqual(sent, ["location set 40.7580000,-73.9855000", "location speed 3",
                                "location go 40.7590000,-73.9850000 40.7600000,-73.9800000", "location off"])
        self.assertNotIn("set_location", mt.build(d, read_only=True))
        self.assertIn("get_location", mt.build(d, read_only=True))


class CliTest(unittest.TestCase):
    def test_lines_sent(self):
        from palemu.cli import controls as cc
        sent = []
        with mock.patch.object(cc, "send_control", lambda iid, line: sent.append((iid, line))):
            for action, args in (("set", ["40.758,-73.9855"]), ("go", ["-33.86,151.2", "--speed", "bike", "--loop"]),
                                 ("natural", ["off"]), ("stop", [])):
                cc.cmd_location(mock.Mock(id="2", action=action, args=args))
        self.assertEqual(sent, [("2", "location set 40.7580000,-73.9855000"), ("2", "location speed bike"),
                                ("2", "location go -33.8600000,151.2000000 loop"), ("2", "location natural 0"),
                                ("2", "location stop")])
        with self.assertRaises(SystemExit):
            cc.cmd_location(mock.Mock(id="2", action="set", args=["nowhere"]))



@unittest.skipUnless(DISPLAY, "needs GTK 4, libadwaita, libshumate and a display")
class WindowTest(unittest.TestCase):
    def setUp(self):
        run = tempfile.mkdtemp()
        os.makedirs(os.path.join(run, "palemu", "3"))
        self.addCleanup(shutil.rmtree, run)
        for p in (mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": run}),
                  mock.patch.object(gl.loc, "home_place", lambda: None),
                  mock.patch.object(gl.loc, "load_saved", lambda _i: {})):
            p.start()
            self.addCleanup(p.stop)
        with open(gl.loc.state_path("3"), "w") as f:
            json.dump({"on": True, "lat": 1.0, "lon": 2.0, "preset": "bike", "natural": True}, f)
        self.win = gl.LocationWindow("3", "Rom #3")
        self.addCleanup(self.win.destroy)

    def test_the_panel_is_open_at_first(self):
        def find(w):
            while w:
                if isinstance(w, gl.Adw.OverlaySplitView):
                    return w
                inside = find(w.get_first_child())
                if inside:
                    return inside
                w = w.get_next_sibling()
        self.assertTrue(find(self.win.get_first_child()).get_show_sidebar())

    def test_what_nobody_took_goes_back_and_says_so_once(self):
        shown = []
        with mock.patch.object(self.win.toasts, "add_toast", shown.append):
            self.win.switch.set_active(False)
            self.win.natural_row.set_active(False)
            self.win.preset_row.set_selected(0)
            for _ in range(5):
                self.win.on_stick(1.0, 0.0)
                self.win.last_stick = 0.0
            self.assertEqual(len(shown), 1)
            shown[0].emit("dismissed")
            self.win.jump((1.0, 1.0))
            self.assertEqual(len(shown), 2)
        self.assertTrue(self.win.switch.get_active() and self.win.natural_row.get_active())
        self.assertEqual(gl.PRESETS[self.win.preset_row.get_selected()][0], "bike")

    def test_a_device_that_stopped_is_nowhere(self):
        os.unlink(gl.loc.state_path("3"))
        self.win.on_changed()
        self.assertFalse(self.win.switch.get_active())
        self.assertEqual(gl.PRESETS[self.win.preset_row.get_selected()][0], "bike")


class WhereAmITest(unittest.TestCase):
    def test_ipinfo_answer(self):
        from palemu.gui import whereami
        doc = {"city": "Winnipeg", "region": "Manitoba", "country": "CA", "loc": "49.8951,-97.1384"}
        self.assertEqual(whereami.parse_ipinfo(doc), (49.8951, -97.1384, "Winnipeg, Manitoba, CA"))
        for bad in ({}, {"loc": "x"}, {"loc": "95,0"}):
            with self.assertRaises(ValueError):
                whereami.parse_ipinfo(bad)

    def find(self, from_ip):
        from palemu.gui import whereami
        got = []
        with mock.patch.object(whereami, "from_ip", from_ip), \
                mock.patch.object(whereami.GLib, "idle_add", lambda fn: fn()), \
                mock.patch.object(whereami.threading, "Thread", lambda target, **kw: mock.Mock(start=target)):
            whereami.find_me(lambda *a: got.append(a), lambda m: got.append(("failed", m)))
        return got

    def test_found_and_not_found(self):
        self.assertEqual(self.find(lambda: (49.9, -97.1, 10000.0, "Winnipeg")), [(49.9, -97.1, 10000.0, "Winnipeg")])
        got = self.find(mock.Mock(side_effect=OSError("offline")))
        self.assertEqual(got[0][0], "failed")
        self.assertIn("search for your town", got[0][1])



class PlacesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": self.tmp.name,
                                           "XDG_RUNTIME_DIR": os.path.join(self.tmp.name, "run")})
        env.start()
        self.addCleanup(env.stop)

    def test_save_find_replace_forget(self):
        self.assertEqual(loc.load_places(), [])
        self.assertEqual(loc.add_place("  Home   base ", 49.9, -97.1), {"name": "Home base", "lat": 49.9, "lon": -97.1})
        loc.add_place("Gym", 49.8, -97.2)
        loc.add_place("home BASE", 50.0, -97.0)                      # the same name: replaced
        self.assertEqual([p["name"] for p in loc.load_places()], ["Gym", "home BASE"])
        self.assertEqual(loc.resolve("HOME base"), (50.0, -97.0))
        self.assertEqual(loc.resolve("49.5, -97.5"), (49.5, -97.5))
        with self.assertRaises(ValueError):
            loc.resolve("nowhere")
        self.assertTrue(loc.remove_place("gym"))
        self.assertFalse(loc.remove_place("gym"))
        self.assertEqual(oct(os.stat(loc.places_path()).st_mode & 0o777), "0o600")

    def test_bad_names_places_and_files(self):
        for name, lat in (("", 1), ("   ", 1), ("40.7,-73.9", 1), ("Far", 95)):
            with self.assertRaises(ValueError):
                loc.add_place(name, lat, 0)
        self.assertEqual(len(loc.add_place("x" * 200, 1, 2)["name"]), loc.PLACE_NAME_MAX)
        with open(loc.places_path(), "w") as f:
            json.dump([{"name": "Ok", "lat": 1, "lon": 2}, {"name": "Bad", "lat": 200, "lon": 2}, "junk", {}], f)
        self.assertEqual(loc.load_places(), [{"name": "Ok", "lat": 1.0, "lon": 2.0}])
        with open(loc.places_path(), "w") as f:
            f.write("not json")
        self.assertEqual(loc.load_places(), [])

    def test_command_line_and_agents_take_names(self):
        from palemu.cli import controls as cc
        from palemu.mcp import tools as mt
        from palemu.mcp.protocol import Server
        from tests.unit.test_mcp import devices
        loc.add_place("Home", 49.9, -97.1)
        sent = []
        with mock.patch.object(cc, "send_control", lambda iid, line: sent.append(line)):
            cc.cmd_location(mock.Mock(id="2", action="go", args=["Home", "49.95,-97.1"]))
            with self.assertRaises(SystemExit):
                cc.cmd_location(mock.Mock(id="2", action="set", args=["Work"]))
        self.assertEqual(sent, ["location go 49.9000000,-97.1000000 49.9500000,-97.1000000"])
        d = devices()
        server = Server(mt.build(d))
        with mock.patch.object(d, "send", lambda iid, line: sent.append(line)):
            self.assertFalse(server.call("set_location", {"device": "1", "place": "home"}).get("isError"))
            self.assertTrue(server.call("set_location", {"device": "1", "place": "Work"}).get("isError"))
            self.assertTrue(server.call("set_location", {"device": "1"}).get("isError"))
        self.assertEqual(sent[-1], "location set 49.9000000,-97.1000000")
        self.assertEqual(json.loads(server.call("list_places", {})["content"][0]["text"])[0]["name"], "Home")

    def test_home(self):
        from palemu.cli import controls as cc
        self.assertIsNone(loc.home_place())
        self.assertFalse(loc.set_home("Home"))                       # not a saved place
        loc.add_place("Home", 49.9, -97.1)
        loc.add_place("Gym", 49.8, -97.2)
        cc.cmd_location(mock.Mock(id="2", action="home", args=["home"]))
        self.assertEqual(loc.home_place()["name"], "Home")
        loc.set_home("Gym")
        self.assertEqual([p["name"] for p in loc.load_places() if p.get("home")], ["Gym"])    # one only
        loc.add_place("gym", 49.85, -97.25)                          # saved again elsewhere: still the home
        self.assertEqual(loc.home_place(), {"name": "gym", "lat": 49.85, "lon": -97.25, "home": True})
        cc.cmd_location(mock.Mock(id="2", action="home", args=["--none"]))
        self.assertIsNone(loc.home_place())
        with self.assertRaises(SystemExit):
            cc.cmd_location(mock.Mock(id="2", action="home", args=["Nowhere"]))

    def test_save_where_the_device_is(self):
        from palemu.cli import controls as cc
        loc.save("2", {"on": False, "lat": 49.9, "lon": -97.1})
        cc.cmd_location(mock.Mock(id="2", action="save", args=["Home", "base"]))
        self.assertEqual(loc.find_place("home base"), {"name": "Home base", "lat": 49.9, "lon": -97.1})
        cc.cmd_location(mock.Mock(id="2", action="forget", args=["Home", "base"]))
        self.assertEqual(loc.load_places(), [])
        with self.assertRaises(SystemExit):
            cc.cmd_location(mock.Mock(id="9", action="save", args=["Nowhere"]))


class EstimateTest(unittest.TestCase):
    def test_words(self):
        self.assertEqual(loc.estimate_text(240, 1.4), "240 m, about 2 min 51 s")
        self.assertEqual(loc.estimate_text(1200, 1.4), "1.2 km, about 14 min")
        self.assertEqual(loc.estimate_text(85000, 13), "85.0 km, about 1 h 49 min")
        self.assertEqual([loc.duration_text(s) for s in (5, 59.6, 600, 3600)], ["5 s", "1 min", "10 min", "1 h"])

    def test_what_is_left_of_a_route(self):
        m = geo.Mover(*TIMES_SQUARE, rng=random.Random(1))
        m.natural = False
        self.assertEqual(m.remaining(), 0.0)
        a = geo.offset(*TIMES_SQUARE, 0.0, 100.0)
        b = geo.offset(*a, 50.0, 0.0)
        m.go([a, b])
        self.assertAlmostEqual(m.remaining(), 150.0, delta=0.1)
        self.assertAlmostEqual(geo.path_length([TIMES_SQUARE, a, b]), 150.0, delta=0.1)
        run(m, 20)
        self.assertAlmostEqual(m.remaining(), 150.0 - 20 * geo.SPEEDS["walk"], delta=2.0)


if __name__ == "__main__":
    unittest.main()
