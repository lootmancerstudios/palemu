# SPDX-License-Identifier: GPL-3.0-or-later
import json
import os
import tempfile
import unittest
from unittest import mock

from palemu import controlmap as cm
from palemu.daemon.rotation import passed_lines
from palemu.session import wlproto as P
from palemu.session.wlproto import msg, parse
from tests.unit.test_proxy import KBD, LSUB, PTR, S, SEAT, V0, XS, Harness, args, fixed, wp

TOUCH = 40
SPACE, W, A, D, F12 = 57, 17, 30, 32, 88
BTN_RIGHT = 0x111


def setUpModule():
    global _conf
    _conf = tempfile.TemporaryDirectory()
    os.environ["XDG_CONFIG_HOME"] = _conf.name


def tearDownModule():
    _conf.cleanup()


class ProfileTest(unittest.TestCase):
    def test_round_trip(self):
        controls = [cm.Control("tap", 0.25, 0.75, key=SPACE),
                    cm.Control("stick", 0.2, 0.7, keys=[W, A, 31, D], r=0.15),
                    cm.Control("aim", 0.6, 0.4, key=BTN_RIGHT, mode="toggle", r=0.3, sens=1.5),
                    cm.Control("swipe", 0.5, 0.6, key=18, x2=0.5, y2=0.3, ms=200),
                    cm.Control("repeat", 0.8, 0.8, key=33, rate=12)]
        back = cm.parse(cm.dumps(controls))
        self.assertEqual([c.to_json() for c in back], [c.to_json() for c in controls])
        self.assertEqual(json.loads(cm.dumps(controls))["controls"][0]["key"], "KEY_SPACE")

    def test_bad_profiles_are_refused(self):
        for doc in ('[]', '{"version": 2}', '{"version": 1, "controls": [{"type": "nope"}]}',
                    '{"version": 1, "controls": [{"type": "tap", "x": 2, "y": 0}]}',
                    '{"version": 1, "controls": [{"type": "tap", "key": "KEY_NOPE"}]}',
                    '{"version": 1, "controls": [{"type": "stick", "keys": ["KEY_W"]}]}'):
            with self.subTest(doc=doc), self.assertRaises(cm.ProfileError):
                cm.parse(doc)

    def test_names_cannot_leave_the_directory(self):
        for bad in ("../x", "a/b", "", "com", ".hidden", "com..x", "x" * 300):
            with self.subTest(bad=bad):
                self.assertFalse(cm.valid_name(bad))
                with self.assertRaises(cm.ProfileError):
                    cm.profile_path(bad)
        self.assertTrue(cm.valid_name("com.example.game"))
        self.assertTrue(cm.valid_name("default"))

    def test_app_profile_then_default(self):
        cm.save("default", [cm.Control("tap", 0.1, 0.1, key=SPACE)])
        cm.save("com.example.game", [cm.Control("tap", 0.9, 0.9, key=SPACE)])
        self.assertEqual(cm.load_for("com.example.game")[0], "com.example.game")
        self.assertEqual(cm.load_for("com.other.app")[0], "default")
        self.assertIn("com.example.game", cm.names())
        os.unlink(cm.profile_path("default"))
        os.unlink(cm.profile_path("com.example.game"))
        self.assertEqual(cm.load_for("com.other.app"), ("com.other.app", []))


class RotationLinesTest(unittest.TestCase):
    def test_only_known_lines_reach_the_window(self):
        rest, out = passed_lines(b"1\napp com.foo.bar\nime 1\napp ../etc\ncontrols edit\nsize 1 2\nap")
        self.assertEqual(out, b"1\napp com.foo.bar\nime 1\n")
        self.assertEqual(rest, b"ap")


class ControlsBase(unittest.TestCase):
    def setUp(self):
        self.h = Harness(zoom="50")
        self.h.setup_globals()
        self.h.create_window()
        self.h.req(msg(V0, P.WP_VIEWPORT_SET_DESTINATION, "ii", 1280, 720),
                   msg(LSUB, P.WL_SUBSURFACE_SET_POSITION, "ii", 0, 0))
        self.h.req(msg(S, P.WL_SURFACE_COMMIT))
        self.h.server_out()
        out = self.h.ev(msg(SEAT, 0, "u", 3))                  # pointer + keyboard: the touch is ours
        self.assertEqual(args(out[0][2], "u"), [3 | P.WL_SEAT_CAPABILITY_TOUCH])
        self.h.req(msg(SEAT, P.WL_SEAT_GET_TOUCH, "n", TOUCH))
        self.h.ev(msg(KBD, P.WL_KEYBOARD_EV_ENTER, "uoa", 1, S, b""))
        self.clock = [100.0]
        p = mock.patch.object(wp.time, "monotonic", lambda: self.clock[0])
        p.start()
        self.addCleanup(p.stop)

    def use(self, *controls):
        self.h.s.ctl_profile = list(controls)
        self.h.s._controls_index()

    def key(self, code, state):
        return self.h.ev(msg(KBD, P.WL_KEYBOARD_EV_KEY, "uuuu", 5, 0, code, state))

    def touches(self, out, op):
        sig = {P.WL_TOUCH_EV_DOWN: "uuoiff", P.WL_TOUCH_EV_MOTION: "uiff", P.WL_TOUCH_EV_UP: "uui"}[op]
        return [args(p, sig) for o, op2, p in out if o == TOUCH and op2 == op]

    def run_ticks(self, n=40):
        out = []
        for _ in range(n):
            self.clock[0] += 0.02
            self.h.s.tick()
            out += parse(bytes(self.h.s2c.out))
            self.h.s2c.out.clear()
        return out

class ControlsTest(ControlsBase):
    def test_tap_holds_a_finger_while_its_key_is_down(self):
        self.use(cm.Control("tap", 0.5, 0.25, key=SPACE))
        out = self.key(SPACE, 1)
        self.assertNotIn(KBD, [o for o, op, p in out])               # Android never sees the key
        down = self.touches(out, P.WL_TOUCH_EV_DOWN)
        self.assertEqual(len(down), 1)
        self.assertEqual((P.fixed_to_float(down[0][4]), P.fixed_to_float(down[0][5])), (640.0, 180.0))
        self.assertEqual(out[-1][:2], (TOUCH, P.WL_TOUCH_EV_FRAME))
        out = self.key(SPACE, 0)
        self.assertEqual([u[2] for u in self.touches(out, P.WL_TOUCH_EV_UP)], [down[0][3]])
        self.assertNotIn(KBD, [o for o, op, p in out])

    def test_unbound_keys_reach_android(self):
        self.use(cm.Control("tap", 0.5, 0.5, key=SPACE))
        out = self.key(W, 1)
        self.assertEqual([o for o, op, p in out], [KBD])

    def test_f12_switches_them_off_and_on(self):
        self.use(cm.Control("tap", 0.5, 0.5, key=SPACE))
        self.assertEqual(self.key(F12, 1), [])
        self.assertEqual(self.key(F12, 0), [])
        self.assertEqual([o for o, op, p in self.key(SPACE, 1)], [KBD])    # off: typing works
        self.key(SPACE, 0)
        self.key(F12, 1)
        self.assertTrue(self.touches(self.key(SPACE, 1), P.WL_TOUCH_EV_DOWN))

    def test_they_stand_aside_while_android_s_keyboard_is_up(self):
        self.use(cm.Control("tap", 0.5, 0.5, key=SPACE))
        self.h.s.cfg.ime = True
        self.assertEqual([o for o, op, p in self.key(SPACE, 1)], [KBD])

    def test_stick_pushes_a_finger_round_its_centre(self):
        self.use(cm.Control("stick", 0.5, 0.5, keys=[W, A, 31, D], r=0.1))
        out = self.key(W, 1)
        down = self.touches(out, P.WL_TOUCH_EV_DOWN)
        self.assertEqual((P.fixed_to_float(down[0][4]), P.fixed_to_float(down[0][5])), (640.0, 360.0))
        moves = self.touches(self.run_ticks(), P.WL_TOUCH_EV_MOTION)
        self.assertGreater(len(moves), 2)                                  # eased over frames
        last = moves[-1]
        self.assertAlmostEqual(P.fixed_to_float(last[2]), 640.0, delta=1)
        self.assertAlmostEqual(P.fixed_to_float(last[3]), 360.0 - 72.0, delta=1)   # r of the 720 side
        self.key(D, 1)
        last = self.touches(self.run_ticks(), P.WL_TOUCH_EV_MOTION)[-1]
        self.assertAlmostEqual(P.fixed_to_float(last[2]) - 640.0, 72.0 / 2 ** 0.5, delta=1)
        self.key(W, 0)
        self.assertEqual(self.touches(self.key(D, 0), P.WL_TOUCH_EV_UP)[0][2], down[0][3])

    def test_aim_drags_a_finger_with_the_mouse(self):
        self.use(cm.Control("aim", 0.5, 0.5, key=BTN_RIGHT, r=0.25),
                 cm.Control("fire", 0.9, 0.5, key=P.BTN_LEFT))
        h = self.h
        h.ev(msg(PTR, P.WL_POINTER_EV_ENTER, "uoff", 6, S, fixed(100.0), fixed(100.0)),
             msg(PTR, P.WL_POINTER_EV_FRAME))
        out = h.ev(msg(PTR, P.WL_POINTER_EV_BUTTON, "uuuu", 7, 0, BTN_RIGHT, 1), msg(PTR, P.WL_POINTER_EV_FRAME))
        self.assertNotIn(PTR, [o for o, op, p in out])
        self.assertEqual(len(self.touches(out, P.WL_TOUCH_EV_DOWN)), 1)
        # no pointer lock in this compositor: the pointer's own moves turn the look
        out = h.ev(msg(PTR, P.WL_POINTER_EV_MOTION, "uff", 0, fixed(110.0), fixed(100.0)),
                   msg(PTR, P.WL_POINTER_EV_FRAME))
        self.assertNotIn(PTR, [o for o, op, p in out])
        move = self.touches(out, P.WL_TOUCH_EV_MOTION)[-1]
        self.assertAlmostEqual(P.fixed_to_float(move[2]), 640.0 + 20.0, delta=0.5)   # 10 px at 50%
        # the left button fires while aiming
        out = h.ev(msg(PTR, P.WL_POINTER_EV_BUTTON, "uuuu", 8, 0, P.BTN_LEFT, 1))
        self.assertEqual(len(self.touches(out, P.WL_TOUCH_EV_DOWN)), 1)
        out = h.ev(msg(PTR, P.WL_POINTER_EV_BUTTON, "uuuu", 9, 0, BTN_RIGHT, 0))
        self.assertEqual(len(self.touches(out, P.WL_TOUCH_EV_UP)), 2)              # the aim and the fire
        self.assertEqual(h.s.fingers, {})
        # not aiming, the left button is a click again
        out = h.ev(msg(PTR, P.WL_POINTER_EV_BUTTON, "uuuu", 10, 0, P.BTN_LEFT, 0),
                   msg(PTR, P.WL_POINTER_EV_BUTTON, "uuuu", 11, 0, P.BTN_LEFT, 1))
        self.assertIn(PTR, [o for o, op, p in out])

    def test_focus_leaving_lifts_every_finger(self):
        self.use(cm.Control("tap", 0.5, 0.5, key=SPACE))
        self.key(SPACE, 1)
        out = self.h.ev(msg(KBD, 2, "uo", 9, S))
        self.assertEqual(len(self.touches(out, P.WL_TOUCH_EV_UP)), 1)
        self.assertEqual(self.h.s.fingers, {})

    def test_fingers_skip_ids_real_touches_hold(self):
        h = self.h
        h.s.touches = {8: ("tree", S)}
        self.use(cm.Control("tap", 0.5, 0.5, key=SPACE))
        self.assertEqual(self.touches(self.key(SPACE, 1), P.WL_TOUCH_EV_DOWN)[0][3], 9)

    def test_app_line_loads_its_profile(self):
        cm.save("com.example.game", [cm.Control("tap", 0.5, 0.5, key=SPACE)])
        self.addCleanup(os.unlink, cm.profile_path("com.example.game"))
        proxy = wp.Proxy("", "", self.h.s.cfg)
        proxy.conns = [mock.Mock(session=self.h.s)]
        proxy.control_lines([b"app com.example.game", b"app ../../etc/x"], user=False)
        self.assertEqual(self.h.s.cfg.app, "com.example.game")
        self.assertEqual(len(self.h.s.ctl_profile), 1)
        # "controls" lines come from the user's socket only, never through Android's pipe
        proxy.control_lines([b"controls off"], user=False)
        self.assertTrue(self.h.s.ctl_on)
        proxy.control_lines([b"controls off"], user=True)
        self.assertFalse(self.h.s.ctl_on)


class OverlayTest(unittest.TestCase):
    def setUp(self):
        self.h = Harness(zoom="50", frame=True)
        self.h.setup_globals(frame_globals=True)
        self.h.create_window()
        self.h.req(msg(V0, P.WP_VIEWPORT_SET_DESTINATION, "ii", 1280, 720),
                   msg(XS, P.XDG_SURFACE_SET_WINDOW_GEOMETRY, "iiii", 0, 0, 1280, 720))
        self.h.req(msg(S, P.WL_SURFACE_COMMIT))
        self.h.ev(msg(KBD, P.WL_KEYBOARD_EV_ENTER, "uoa", 1, S, b""))
        self.addCleanup(lambda: [os.close(fd) for fd in self.h.c2s.fds])

    def test_edit_place_bind_save(self):
        h = self.h
        f = h.s.window.frame
        self.assertEqual(h.s.ovl_size, (640, 360))
        h.s.do_action("controls")
        self.assertTrue(h.s.ctl_editing)
        out = h.server_out()
        self.assertIn((f["overlay"], P.WL_SURFACE_SET_INPUT_REGION), [(o, op) for o, op, p in out])
        # click Tap in the palette, bind it to Space, drag it, save
        tap = [b for b in wp_palette(640) if b[0] == "tap"][0]
        x, y = tap[1] + tap[3] / 2, tap[2] + tap[4] / 2
        h.ev(msg(PTR, P.WL_POINTER_EV_ENTER, "uoff", 6, f["overlay"], fixed(x), fixed(y)),
             msg(PTR, P.WL_POINTER_EV_BUTTON, "uuuu", 7, 0, P.BTN_LEFT, 1),
             msg(PTR, P.WL_POINTER_EV_BUTTON, "uuuu", 8, 0, P.BTN_LEFT, 0))
        self.assertEqual([c.type for c in h.s.ovl_edit], ["tap"])
        self.assertEqual(h.ev(msg(KBD, P.WL_KEYBOARD_EV_KEY, "uuuu", 9, 0, SPACE, 1)), [])   # the editor's
        self.assertEqual(h.s.ovl_edit[0].key, SPACE)
        h.ev(msg(PTR, P.WL_POINTER_EV_MOTION, "uff", 0, fixed(320.0), fixed(180.0)),
             msg(PTR, P.WL_POINTER_EV_BUTTON, "uuuu", 10, 0, P.BTN_LEFT, 1),
             msg(PTR, P.WL_POINTER_EV_MOTION, "uff", 0, fixed(480.0), fixed(270.0)),
             msg(PTR, P.WL_POINTER_EV_BUTTON, "uuuu", 11, 0, P.BTN_LEFT, 0))
        self.assertAlmostEqual(h.s.ovl_edit[0].x, 0.75)
        self.assertAlmostEqual(h.s.ovl_edit[0].y, 0.75)
        h.ev(msg(KBD, P.WL_KEYBOARD_EV_KEY, "uuuu", 12, 0, 28, 1))          # Enter saves
        self.assertFalse(h.s.ctl_editing)
        self.assertEqual(h.events[-1], "controls saved default")
        self.addCleanup(os.unlink, cm.profile_path("default"))
        self.assertEqual([c.to_json() for c in cm.load("default")], [c.to_json() for c in h.s.ctl_profile])

    def test_escape_cancels(self):
        h = self.h
        h.s.do_action("controls")
        h.s._overlay_add("tap")
        h.ev(msg(KBD, P.WL_KEYBOARD_EV_KEY, "uuuu", 9, 0, 1, 1))      # deselects
        h.ev(msg(KBD, P.WL_KEYBOARD_EV_KEY, "uuuu", 10, 0, 1, 1))     # leaves
        self.assertFalse(h.s.ctl_editing)
        self.assertEqual(h.s.ctl_profile, [])


class GamepadTest(unittest.TestCase):
    def pad(self):
        from palemu.session.proxy import gamepad
        r, w = os.pipe()
        os.set_blocking(r, False)
        self.addCleanup(os.close, r)
        self.addCleanup(os.close, w)
        got = []
        pad = gamepad.Pad("/dev/input/event99", r, lambda *a: got.append(a))
        pad.axes = {gamepad.ABS_X: (0, 32767, 0.15), gamepad.ABS_Y: (0, 32767, 0.15),
                    gamepad.ABS_RZ: (0, 255, 0.15)}
        return gamepad, pad, w, got

    def feed(self, gp, pad, w, *events):
        os.write(w, b"".join(gp.EVENT.pack(0, 0, *e) for e in events))
        pad.on_event(None, None)

    def test_sticks_triggers_hats_and_buttons(self):
        gp, pad, w, got = self.pad()
        left = cm.CODES["ABS_LEFT_STICK"]
        self.feed(gp, pad, w, (gp.EV_ABS, gp.ABS_X, 2000))                 # inside the dead zone
        self.assertEqual(got[-1], ("stick", left, (0.0, 0.0)))
        self.feed(gp, pad, w, (gp.EV_ABS, gp.ABS_X, 32767))
        self.assertEqual(got[-1], ("stick", left, (1.0, 0.0)))
        self.feed(gp, pad, w, (gp.EV_ABS, gp.ABS_Y, -32767))
        self.assertEqual(got[-1], ("stick", left, (1.0, -1.0)))
        got.clear()
        self.feed(gp, pad, w, (gp.EV_ABS, gp.ABS_RZ, 200), (gp.EV_ABS, gp.ABS_RZ, 250),
                  (gp.EV_KEY, cm.CODES["BTN_TR2"], 1), (gp.EV_ABS, gp.ABS_RZ, 10))
        self.assertEqual(got, [("button", cm.CODES["BTN_TR2"], True), ("button", cm.CODES["BTN_TR2"], False)])
        got.clear()
        self.feed(gp, pad, w, (gp.EV_ABS, gp.ABS_HAT0X, -1), (gp.EV_ABS, gp.ABS_HAT0X, 0),
                  (gp.EV_KEY, cm.CODES["BTN_SOUTH"], 1), (gp.EV_KEY, cm.CODES["BTN_SOUTH"], 2))
        self.assertEqual(got, [("button", cm.CODES["BTN_DPAD_LEFT"], True),
                               ("button", cm.CODES["BTN_DPAD_LEFT"], False),
                               ("button", cm.CODES["BTN_SOUTH"], True)])       # autorepeat ignored

    def test_pads_open_only_with_focus(self):
        import selectors
        from palemu.session.proxy import gamepad
        d = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(d))
        path = os.path.join(d, "event5")
        os.mkfifo(path)
        keep = os.open(path, os.O_RDWR)           # a writer, so reads don't see EOF
        self.addCleanup(os.close, keep)
        sel = selectors.DefaultSelector()
        pads = gamepad.Gamepads(sel, lambda *a: None)
        with mock.patch.object(gamepad, "joysticks", lambda: [path]), \
                mock.patch.object(gamepad.Pad, "__init__", lambda self, p, fd, cb: (
                    setattr(self, "path", p), setattr(self, "fd", fd), setattr(self, "on_input", cb),
                    setattr(self, "held", set()), setattr(self, "sticks", {}), setattr(self, "axes", {}))[0]):
            pads.set_active(True)
            self.assertEqual(list(pads.pads), [path])
            pads.set_active(False)
            self.assertEqual(pads.pads, {})
        self.assertEqual(len(sel.get_map()), 0)


class PadControlsTest(ControlsBase):
    def test_buttons_and_sticks_drive_controls(self):
        h = self.h
        h.s.cfg.app = ""
        self.use(cm.Control("tap", 0.9, 0.5, key=cm.CODES["BTN_SOUTH"]),
                 cm.Control("stick", 0.5, 0.5, keys=[W, A, 31, D], r=0.1),
                 cm.Control("aim", 0.25, 0.25, key=BTN_RIGHT, r=0.2))
        h.s._focus(True)
        h.s.pad_input("button", cm.CODES["BTN_SOUTH"], True)
        self.assertEqual(len(self.touches(self.flush(), P.WL_TOUCH_EV_DOWN)), 1)
        h.s.pad_input("stick", cm.CODES["ABS_LEFT_STICK"], (0.0, -1.0))
        out = self.flush()
        self.assertEqual(len(self.touches(out, P.WL_TOUCH_EV_DOWN)), 1)
        self.assertAlmostEqual(P.fixed_to_float(self.touches(out, P.WL_TOUCH_EV_MOTION)[-1][3]), 360 - 72, delta=1)
        h.s.pad_input("stick", cm.CODES["ABS_LEFT_STICK"], (0.0, 0.0))
        self.assertEqual(len(self.touches(self.flush(), P.WL_TOUCH_EV_UP)), 1)
        # the right stick turns the aim's look over the frames it leans
        h.s.pad_input("stick", cm.CODES["ABS_RIGHT_STICK"], (1.0, 0.0))
        self.assertTrue(h.s.ctl_aim)
        self.assertIsNone(h.s.ctl_lock)                         # no pointer lock for a pad
        moves = self.touches(self.run_ticks(5), P.WL_TOUCH_EV_MOTION)
        self.assertGreater(len(moves), 2)
        h.s.pad_input("stick", cm.CODES["ABS_RIGHT_STICK"], (0.0, 0.0))
        self.assertIsNone(h.s.ctl_aim)
        h.s._focus(False)

    def flush(self):
        out = parse(bytes(self.h.s2c.out))
        self.h.s2c.out.clear()
        return out


def wp_palette(width):
    from palemu.session import controls_draw
    return controls_draw.palette_layout(width)


if __name__ == "__main__":
    unittest.main()
