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
from tests.unit.test_proxy import KBD, LSUB, PTR, REG, S, SEAT, V0, XS, Harness, args, fixed, wp

TOUCH = 40
SPACE, W, A, D, F12 = 57, 17, 30, 32, 88
BTN_RIGHT = 0x111


def setUpModule():
    global _conf, _env
    _conf = tempfile.TemporaryDirectory()
    _env = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": _conf.name})
    _env.start()


def tearDownModule():
    _env.stop()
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

    def mods(self, depressed):
        self.h.ev(msg(KBD, P.WL_KEYBOARD_EV_MODIFIERS, "uuuuu", 5, depressed, 0, 0, 0))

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


class PointerReplacedTest(ControlsBase):
    """The HWC gets a new wl_pointer (a mouse plugged in again): aiming locks that one."""
    REL, LOCK = "zwp_relative_pointer_manager_v1", "zwp_pointer_constraints_v1"

    def setUp(self):
        super().setUp()
        self.h.ev(msg(REG, P.WL_REGISTRY_EV_GLOBAL, "usu", 31, self.REL, 1),
                  msg(REG, P.WL_REGISTRY_EV_GLOBAL, "usu", 32, self.LOCK, 1))
        self.use(cm.Control("aim", 0.6, 0.4, key=BTN_RIGHT, mode="toggle", r=0.3))

    def aim(self, pointer):
        """The pointers what aiming made was made for."""
        h = self.h
        h.ev(msg(pointer, P.WL_POINTER_EV_ENTER, "uoff", 6, S, fixed(100.0), fixed(100.0)))
        h.server_out()
        h.ev(msg(pointer, P.WL_POINTER_EV_BUTTON, "uuuu", 7, 0, BTN_RIGHT, 1))
        out, mine = h.server_out(), h.s.my_globals
        return ([args(p, "no")[1] for o, op, p in out if (o, op) == (mine[self.REL], 1)]
                + [args(p, "noo")[2] for o, op, p in out if (o, op) == (mine[self.LOCK], 1)])

    def replaced(self, new, *events):
        s = self.h.s
        old = [s.ctl_relative, s.ctl_lock]
        self.h.ev(*events)
        out = self.h.server_out() + self.h.req(msg(SEAT, P.WL_SEAT_GET_POINTER, "n", new))
        self.assertEqual(sorted(o for o, op, p in out if o in old and op == 0), sorted(old))
        s.controls_release()
        self.assertEqual(self.aim(new), [new, new])

    def test_the_old_one_is_gone_first(self):
        self.assertEqual(self.aim(PTR), [PTR, PTR])
        self.replaced(PTR, msg(1, P.WL_DISPLAY_EV_DELETE_ID, "u", PTR))      # its id is used again

    def test_the_new_one_comes_first(self):
        self.aim(PTR)
        self.replaced(45)
        self.h.ev(msg(1, P.WL_DISPLAY_EV_DELETE_ID, "u", PTR))
        self.assertIsNotNone(self.h.s.ctl_lock)                              # the new one's stays


class SwitchingWindowsTest(ControlsBase):
    """Input sync when the leader's window loses the focus with something held."""

    def setUp(self):
        super().setUp()
        self.sent = []
        self.h.s.cfg.sync_members, self.h.s.cfg.sync_send = ["3", "4"], self.sent.append

    def test_what_the_leader_held_is_let_go_on_the_followers(self):
        self.use(cm.Control("tap", x=.5, y=.5, key=cm.CODES["KEY_W"]))
        self.key(cm.CODES["KEY_W"], 1)
        self.h.ev(msg(KBD, P.WL_KEYBOARD_EV_LEAVE, "uo", 6, S))
        self.assertEqual([line.split()[2] for line in self.sent], ["down", "up"])

    def test_and_a_drag_whose_release_goes_to_another_window(self):
        self.h.s.sync_ptr = True
        self.h.ev(msg(KBD, P.WL_KEYBOARD_EV_LEAVE, "uo", 6, S))
        self.assertEqual(self.sent, ["sync 3 lift"])

    def follow(self):
        self.h.ev(msg(KBD, P.WL_KEYBOARD_EV_LEAVE, "uo", 6, S))
        self.sent.clear()
        self.h.s.sync_apply(["down", "f0", "0.5", "0.5"])
        self.assertIn(("sync", "f0"), self.h.s.fingers)

    def test_a_follower_lets_go_when_told(self):
        self.follow()
        self.h.s.sync_apply(["lift"])
        self.assertEqual(self.h.s.fingers, {})

    def test_a_follower_lets_go_as_it_takes_the_focus(self):
        self.follow()
        out = self.h.ev(msg(KBD, P.WL_KEYBOARD_EV_ENTER, "uoa", 7, S, b""))
        self.assertEqual(self.h.s.fingers, {})
        self.assertEqual(len(self.touches(out, P.WL_TOUCH_EV_UP)), 1)
        self.assertEqual(self.sent, [])                 # not this device's own doing

    def test_a_macro_on_the_group_isn_t_cut_off(self):
        self.h.s.mac_play, self.h.s.sync_ptr = {"macro": None}, True
        with mock.patch.object(self.h.s, "macro_step"), mock.patch.object(self.h.s, "_macro_control_let_go"):
            self.h.ev(msg(KBD, P.WL_KEYBOARD_EV_LEAVE, "uo", 6, S))
        self.assertNotIn("sync 3 lift", self.sent)


class EscInFullscreenTest(ControlsBase):
    ESC = 1

    def setUp(self):
        super().setUp()
        self.h.s.window.fullscreen = True

    def esc(self):
        with mock.patch.object(self.h.s, "macro_stop") as stop, mock.patch.object(self.h.s, "toggle_fullscreen") as fs:
            self.key(self.ESC, 1)
            self.key(self.ESC, 0)
        return stop.called, fs.called

    def test_it_stops_a_macro_first(self):
        self.h.s.mac_play = {"macro": None}
        self.assertEqual(self.esc(), (True, False))
        self.h.s.mac_play = None
        self.assertEqual(self.esc(), (False, True))

    def test_it_is_the_editor_s_first(self):
        self.h.s.ctl_editing = True
        with mock.patch.object(self.h.s, "overlay_edit") as edit:
            self.assertEqual(self.esc(), (False, False))
        edit.assert_called_with(False)


class ClipboardKeysTest(ControlsBase):
    """Ctrl+X, C and V in a text box, as the keys Android's text boxes take themselves."""
    CTRL, C, V, X, COPY, PASTE, CUT = 29, 46, 47, 45, 133, 135, 137

    def setUp(self):
        super().setUp()
        self.h.s.cfg.ime = True

    def keys(self, out):
        return [tuple(args(p, "uuuu")[2:]) for o, op, p in out if o == KBD and op == P.WL_KEYBOARD_EV_KEY]

    def hold_ctrl(self, mods=4):
        self.assertEqual(self.keys(self.key(self.CTRL, 1)), [(self.CTRL, 1)])
        self.mods(mods)

    def test_ctrl_v_is_the_paste_key_with_ctrl_let_go_for_it(self):
        self.hold_ctrl()
        around = [(self.CTRL, 0), (self.PASTE, 1), (self.PASTE, 0), (self.CTRL, 1)]
        for _ in range(2):                                      # again, Ctrl still held
            self.assertEqual(self.keys(self.key(self.V, 1)), around)
            self.assertEqual(self.key(self.V, 0), [])
        self.assertEqual(self.keys(self.key(self.CTRL, 0)), [(self.CTRL, 0)])
        self.mods(0)
        self.assertEqual(self.keys(self.key(self.V, 1)), [(self.V, 1)])     # a plain v again

    def test_ctrl_let_go_in_the_same_read_is_not_left_held(self):
        self.hold_ctrl()
        out = self.h.ev(*(msg(KBD, P.WL_KEYBOARD_EV_KEY, "uuuu", 5, 0, k, st)
                          for k, st in ((self.V, 1), (self.V, 0), (self.CTRL, 0))))
        self.assertEqual(self.keys(out)[-2:], [(self.CTRL, 1), (self.CTRL, 0)])

    def test_copy_and_cut_and_the_locks(self):
        self.hold_ctrl(mods=4 | 2 | 16)
        self.assertIn((self.COPY, 1), self.keys(self.key(self.C, 1)))
        self.assertIn((self.CUT, 1), self.keys(self.key(self.X, 1)))

    def test_left_alone(self):
        self.hold_ctrl()
        s = self.h.s
        for why, change in (("no text box", lambda: setattr(s.cfg, "ime", False)),
                            ("a terminal", lambda: (setattr(s.cfg, "ime", True), setattr(s.cfg, "app", "com.termux"))),
                            ("Ctrl+Shift", lambda: (setattr(s.cfg, "app", ""), self.mods(5)))):
            with self.subTest(why):
                change()
                self.assertEqual(self.keys(self.key(self.V, 1)), [(self.V, 1)])
                self.key(self.V, 0)

    def test_ctrl_forgotten_when_the_focus_goes(self):
        self.hold_ctrl()
        self.h.ev(msg(KBD, P.WL_KEYBOARD_EV_LEAVE, "uo", 6, S))
        self.assertEqual(self.h.s.ctrl_down, set())

    def test_recorded_but_not_sent_to_followers(self):
        self.hold_ctrl()
        with mock.patch.object(self.h.s, "macro_record") as rec, mock.patch.object(self.h.s, "_sync_send") as sync, \
                mock.patch.object(self.h.s, "sync_leading", lambda: True):
            self.key(self.V, 1)
        # Ctrl let go in the macro too, or the Paste key would play back with it held
        self.assertEqual([c.args[0] for c in rec.call_args_list],
                         ["key 29 0", "key 135 1", "key 135 0", "key 29 1"])
        sync.assert_not_called()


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
        # not aiming, the left button is a finger on Android again, where the pointer is
        out = h.ev(msg(PTR, P.WL_POINTER_EV_BUTTON, "uuuu", 10, 0, P.BTN_LEFT, 0),
                   msg(PTR, P.WL_POINTER_EV_BUTTON, "uuuu", 11, 0, P.BTN_LEFT, 1))
        self.assertNotIn(PTR, [o for o, op, p in out])
        self.assertEqual(len(self.touches(out, P.WL_TOUCH_EV_DOWN)), 1)
        self.assertEqual(list(h.s.fingers), [("left",)])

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

    def test_saved_for_the_app_it_was_opened_on(self):
        """Another app may come to the front meanwhile: its controls are its own."""
        h = self.h
        other = [cm.Control("tap", 0.1, 0.1, key=W)]
        cm.save("com.game.b", other)
        self.addCleanup(os.unlink, cm.profile_path("com.game.b"))
        h.s.cfg.app = "com.game.a"
        h.s.app_changed()
        h.s.do_action("controls")
        h.s._overlay_add("tap")
        h.s._overlay_bind(SPACE)
        h.s.cfg.app = "com.game.b"
        h.s.app_changed()
        h.s._overlay_save()
        self.addCleanup(os.unlink, cm.profile_path("com.game.a"))
        self.assertEqual(h.events[-1], "controls saved com.game.a")
        self.assertEqual([c.key for c in cm.load("com.game.a")], [SPACE])
        self.assertEqual([c.key for c in cm.load("com.game.b")], [W])
        self.assertEqual((h.s.ctl_name, [c.key for c in h.s.ctl_profile]), ("com.game.b", [W]))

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


class HeroBase(ControlsBase):
    """Controls that go by where the pointer lies from the hero (view 1280x720, zoom 50%)."""
    Q, C = 16, 46

    def skill(self, **kw):
        return cm.Control("skill", 0.75, 0.75, key=self.Q, r=0.1, x2=0.5, y2=0.5, reach=0.25, **kw)

    def pointer(self, x, y, enter=False):
        if enter:
            return self.h.ev(msg(PTR, P.WL_POINTER_EV_ENTER, "uoff", 6, S, fixed(x), fixed(y)),
                             msg(PTR, P.WL_POINTER_EV_FRAME))
        return self.h.ev(msg(PTR, P.WL_POINTER_EV_MOTION, "uff", 0, fixed(x), fixed(y)),
                         msg(PTR, P.WL_POINTER_EV_FRAME))

    def at(self, touch, xi=2):
        return P.fixed_to_float(touch[xi]), P.fixed_to_float(touch[xi + 1])


class SkillTest(HeroBase):
    """A skill button is dragged the way the pointer lies from the hero."""

    def test_held_it_follows_the_pointer_and_casts_when_let_go(self):
        self.use(self.skill())
        self.pointer(420.0, 180.0, enter=True)          # 200 px right of the hero: past its reach
        out = self.key(self.Q, 1)
        self.assertNotIn(KBD, [o for o, op, p in out])
        down = self.touches(out, P.WL_TOUCH_EV_DOWN)
        self.assertEqual(self.at(down[0], 4), (960.0, 540.0))               # on the button
        self.assertEqual(self.touches(out, P.WL_TOUCH_EV_MOTION), [])       # dragged a frame later
        moves = self.touches(self.run_ticks(3), P.WL_TOUCH_EV_MOTION)
        self.assertEqual([self.at(m) for m in moves], [(1032.0, 540.0)])    # as far as the button lets it
        self.assertIn(PTR, [o for o, op, p in self.pointer(365.0, 180.0)])  # Android keeps its pointer
        moves = self.touches(self.run_ticks(1), P.WL_TOUCH_EV_MOTION)
        self.assertEqual([self.at(m) for m in moves], [(996.0, 540.0)])     # 90 px of 180: half way
        self.pointer(320.0, 90.0)                                           # straight above the hero
        last = self.touches(self.run_ticks(1), P.WL_TOUCH_EV_MOTION)[-1]
        self.assertEqual(self.at(last), (960.0, 468.0))
        self.assertEqual(self.touches(self.run_ticks(5), P.WL_TOUCH_EV_UP), [])   # held: nothing lifts
        self.key(self.Q, 0)
        self.assertEqual([u[2] for u in self.touches(self.run_ticks(1), P.WL_TOUCH_EV_UP)], [down[0][3]])
        self.assertEqual(self.h.s.fingers, {})
        self.assertEqual(self.h.s.ctl_skills, {})

    def test_a_key_let_go_at_once_still_drags_before_it_lifts(self):
        self.use(self.skill())
        self.pointer(320.0, 280.0, enter=True)          # below the hero
        self.key(self.Q, 1)
        self.assertEqual(self.touches(self.key(self.Q, 0), P.WL_TOUCH_EV_UP), [])
        kinds = [op for o, op, p in self.run_ticks(6) if o == TOUCH and op != P.WL_TOUCH_EV_FRAME]
        self.assertEqual(kinds, [P.WL_TOUCH_EV_MOTION, P.WL_TOUCH_EV_UP])

    def test_quick_casts_by_itself(self):
        self.use(self.skill(mode="quick"))
        self.pointer(220.0, 180.0, enter=True)          # left of the hero
        self.assertEqual(len(self.touches(self.key(self.Q, 1), P.WL_TOUCH_EV_DOWN)), 1)
        out = self.run_ticks(6)
        self.assertEqual([self.at(m) for m in self.touches(out, P.WL_TOUCH_EV_MOTION)], [(888.0, 540.0)])
        self.assertEqual(len(self.touches(out, P.WL_TOUCH_EV_UP)), 1)
        self.assertEqual(self.key(self.Q, 0), [])                           # the key's release is ours too
        self.assertEqual(self.h.s.fingers, {})

    def test_without_a_pointer_it_is_a_tap(self):
        self.use(self.skill(mode="quick"))
        self.key(self.Q, 1)
        out = self.run_ticks(6)
        self.assertEqual(self.touches(out, P.WL_TOUCH_EV_MOTION), [])
        self.assertEqual(len(self.touches(out, P.WL_TOUCH_EV_UP)), 1)

    def test_cancel_lifts_a_held_skill_on_the_cancel_button(self):
        self.use(self.skill(), cm.Control("cancel", 0.9, 0.25, key=self.C))
        self.pointer(420.0, 180.0, enter=True)
        self.key(self.Q, 1)
        self.run_ticks(3)
        self.assertNotIn(KBD, [o for o, op, p in self.key(self.C, 1)])
        out = self.run_ticks(5)
        self.assertEqual(self.at(self.touches(out, P.WL_TOUCH_EV_MOTION)[-1]), (1152.0, 180.0))
        self.assertEqual(len(self.touches(out, P.WL_TOUCH_EV_UP)), 1)
        kinds = [op for o, op, p in out if o == TOUCH and op != P.WL_TOUCH_EV_FRAME]
        self.assertEqual(kinds[-1], P.WL_TOUCH_EV_UP)                       # dragged there, then lifted
        self.key(self.C, 0)
        self.key(self.Q, 0)
        self.pointer(300.0, 180.0)
        self.assertEqual([o for o, op, p in self.run_ticks(3) if o == TOUCH], [])   # nothing more

    def test_cancel_s_key_is_android_s_while_no_skill_is_held(self):
        self.use(self.skill(), cm.Control("cancel", 0.9, 0.25, key=self.C))
        self.assertEqual([o for o, op, p in self.key(self.C, 1)], [KBD])
        self.assertEqual([o for o, op, p in self.key(self.C, 0)], [KBD])

    def test_focus_leaving_lets_go_of_it(self):
        self.use(self.skill())
        self.pointer(420.0, 180.0, enter=True)
        self.key(self.Q, 1)
        self.run_ticks(3)
        out = self.h.ev(msg(KBD, 2, "uo", 9, S))
        self.assertEqual(len(self.touches(out, P.WL_TOUCH_EV_UP)), 1)
        self.assertEqual(self.h.s.ctl_skills, {})
        self.assertEqual([o for o, op, p in self.run_ticks(3) if o == TOUCH], [])

    def test_on_a_pad_button_the_right_stick_aims_it(self):
        h = self.h
        h.s.cfg.app = ""
        west = cm.CODES["BTN_WEST"]
        self.use(cm.Control("skill", 0.75, 0.75, key=west, r=0.1))
        self.pointer(420.0, 180.0, enter=True)          # the pointer has no say on a pad
        h.s._focus(True)
        h.s.pad_input("stick", cm.CODES["ABS_RIGHT_STICK"], (0.0, -1.0))
        h.s.pad_input("button", west, True)
        self.assertEqual(self.at(self.touches(self.run_ticks(3), P.WL_TOUCH_EV_MOTION)[-1]), (960.0, 468.0))
        h.s.pad_input("stick", cm.CODES["ABS_RIGHT_STICK"], (0.5, 0.0))
        self.assertEqual(self.at(self.touches(self.run_ticks(2), P.WL_TOUCH_EV_MOTION)[-1]), (996.0, 540.0))
        h.s.pad_input("button", west, False)
        self.assertEqual(len(self.touches(self.run_ticks(2), P.WL_TOUCH_EV_UP)), 1)
        h.s._focus(False)

    def test_profile_round_trip_and_limits(self):
        controls = [self.skill(mode="quick", axis=cm.AXES[0]), cm.Control("cancel", 0.9, 0.25, key=BTN_RIGHT)]
        back = cm.parse(cm.dumps(controls))
        self.assertEqual([c.to_json() for c in back], [c.to_json() for c in controls])
        self.assertEqual((back[0].mode, back[0].reach, back[0].axis), ("quick", 0.25, cm.AXES[0]))
        plain = cm.parse('{"version": 1, "controls": [{"type": "skill", "key": "KEY_Q", "x": 0.8, "y": 0.8}]}')[0]
        self.assertEqual((plain.mode, plain.r, plain.x2, plain.y2, plain.reach), ("hold", 0.1, 0.5, 0.5, 0.3))
        for bad in ('"mode": "toggle"', '"reach": 0', '"reach": 2', '"x2": -1', '"r": "big"'):
            doc = '{"version": 1, "controls": [{"type": "skill", "x": 0.5, "y": 0.5, %s}]}' % bad
            with self.subTest(bad=bad), self.assertRaises(cm.ProfileError):
                cm.parse(doc)


class MoveTest(HeroBase):
    """A move control pushes the game's joystick the way the pointer lies from the hero."""

    def move(self, **kw):
        return cm.Control("move", 0.25, 0.75, key=BTN_RIGHT, r=0.1, x2=0.5, y2=0.5, **kw)

    def button(self, pressed, serial=7):
        return self.h.ev(msg(PTR, P.WL_POINTER_EV_BUTTON, "uuuu", serial, 0, BTN_RIGHT, 1 if pressed else 0),
                         msg(PTR, P.WL_POINTER_EV_FRAME))

    def test_held_the_hero_walks_towards_the_pointer(self):
        self.use(self.move())
        self.pointer(400.0, 180.0, enter=True)          # a little right of the hero
        out = self.button(True)
        self.assertNotIn(PTR, [o for o, op, p in out])                      # the game never sees the click
        down = self.touches(out, P.WL_TOUCH_EV_DOWN)
        self.assertEqual(self.at(down[0], 4), (320.0, 540.0))               # on the joystick
        last = self.touches(self.run_ticks(3), P.WL_TOUCH_EV_MOTION)[-1]
        self.assertEqual(self.at(last), (392.0, 540.0))                     # all the way over, however near
        self.pointer(320.0, 300.0)                                          # below the hero
        self.assertEqual(self.at(self.touches(self.run_ticks(1), P.WL_TOUCH_EV_MOTION)[-1]), (320.0, 612.0))
        self.pointer(325.0, 182.0)                                          # on the hero: the joystick rests
        self.assertEqual(self.at(self.touches(self.run_ticks(1), P.WL_TOUCH_EV_MOTION)[-1]), (320.0, 540.0))
        self.assertEqual(self.touches(self.run_ticks(5), P.WL_TOUCH_EV_UP), [])
        out = self.button(False, 8)
        self.assertEqual([u[2] for u in self.touches(out, P.WL_TOUCH_EV_UP)], [down[0][3]])   # at once
        self.assertEqual(self.h.s.ctl_skills, {})

    def test_toggled_it_walks_from_one_press_to_the_next(self):
        self.use(self.move(mode="toggle"))
        self.pointer(400.0, 180.0, enter=True)
        self.button(True)
        self.assertEqual(self.touches(self.button(False, 8), P.WL_TOUCH_EV_UP), [])
        self.pointer(240.0, 180.0)                                          # it goes on following
        self.assertEqual(self.at(self.touches(self.run_ticks(2), P.WL_TOUCH_EV_MOTION)[-1]), (248.0, 540.0))
        self.assertEqual(len(self.touches(self.button(True, 9), P.WL_TOUCH_EV_UP)), 1)
        self.assertEqual(self.h.s.fingers, {})

    def test_skill_cancel_leaves_it_walking(self):
        self.use(self.move(), self.skill(), cm.Control("cancel", 0.9, 0.25, key=self.C))
        self.pointer(400.0, 180.0, enter=True)
        self.button(True)
        self.run_ticks(2)
        self.assertEqual([o for o, op, p in self.key(self.C, 1)], [KBD])    # no skill held: the game's key
        self.key(self.C, 0)
        self.key(self.Q, 1)
        self.run_ticks(2)
        self.key(self.C, 1)
        self.assertEqual(len(self.touches(self.run_ticks(5), P.WL_TOUCH_EV_UP)), 1)   # the skill's finger only
        self.assertEqual(list(self.h.s.ctl_skills), [0])

    def test_profile_round_trip_and_limits(self):
        controls = [self.move(mode="toggle")]
        back = cm.parse(cm.dumps(controls))
        self.assertEqual([c.to_json() for c in back], [c.to_json() for c in controls])
        plain = cm.parse('{"version": 1, "controls": [{"type": "move", "key": "BTN_RIGHT", "x": 0.2, "y": 0.8}]}')[0]
        self.assertEqual((plain.mode, plain.r, plain.x2, plain.y2), ("hold", 0.1, 0.5, 0.5))
        with self.assertRaises(cm.ProfileError):
            cm.parse('{"version": 1, "controls": [{"type": "move", "x": 0.2, "y": 0.8, "mode": "quick"}]}')


class SkillEditTest(unittest.TestCase):
    Q, T = 16, 20
    setUp = OverlayTest.setUp

    def press(self, x, y, pressed, serial=20):
        return self.h.ev(msg(PTR, P.WL_POINTER_EV_BUTTON, "uuuu", serial, 0, P.BTN_LEFT, 1 if pressed else 0))

    def move(self, x, y):
        self.h.ev(msg(PTR, P.WL_POINTER_EV_MOTION, "uff", 0, fixed(x), fixed(y)))

    def test_skills_share_the_hero_s_cross(self):
        h = self.h
        f = h.s.window.frame
        h.s.do_action("controls")
        self.assertEqual({a for a, *_ in wp_palette(640)} >= {"skill", "cancel", "save", "leave"}, True)
        h.s._overlay_add("skill")
        h.s.ovl_edit[0].x2, h.s.ovl_edit[0].y2, h.s.ovl_edit[0].reach = 0.5, 0.4, 0.2
        h.s._overlay_add("skill")
        first, second = h.s.ovl_edit
        self.assertEqual((second.x2, second.y2, second.reach), (0.5, 0.4, 0.2))
        self.assertNotEqual((first.x, first.y), (second.x, second.y))
        # the cross is dragged with the first selected: it keeps the selection, the other goes along
        h.s._overlay_select(0)
        h.ev(msg(PTR, P.WL_POINTER_EV_ENTER, "uoff", 6, f["overlay"], fixed(320.0), fixed(144.0)))
        self.press(320.0, 144.0, True)
        self.move(160.0, 90.0)
        self.press(160.0, 90.0, False, 21)
        self.assertEqual(h.s.ovl_sel, 0)
        self.assertEqual([(c.x2, c.y2) for c in h.s.ovl_edit], [(0.25, 0.25)] * 2)
        # the wheel on the cross sets the pointer's reach, on the button the finger's
        h.ev(msg(PTR, P.WL_POINTER_EV_AXIS, "uuf", 0, 0, fixed(-10.0)))
        self.assertGreater(first.reach, 0.2)
        self.assertEqual(first.r, 0.1)
        self.move(first.x * 640, first.y * 360)
        h.ev(msg(PTR, P.WL_POINTER_EV_AXIS, "uuf", 0, 0, fixed(-10.0)))
        self.assertGreater(first.r, 0.1)
        # a move control goes by the same hero
        h.s._overlay_add("move")
        move = h.s.ovl_edit[2]
        self.assertEqual((move.x2, move.y2, move.key), (0.25, 0.25, BTN_RIGHT))
        self.assertIn("joystick", h.s.ovl_msg)
        self.move(160.0, 90.0)
        self.press(160.0, 90.0, True, 22)
        self.move(320.0, 180.0)
        self.press(320.0, 180.0, False, 23)
        self.assertEqual(h.s.ovl_sel, 2)
        self.assertEqual([(c.x2, c.y2) for c in h.s.ovl_edit], [(0.5, 0.5)] * 3)
        h.ev(msg(KBD, P.WL_KEYBOARD_EV_KEY, "uuuu", 30, 0, self.T, 1))
        self.assertEqual(move.mode, "toggle")

    def test_t_switches_between_held_and_quick(self):
        h = self.h
        h.s.do_action("controls")
        h.s._overlay_add("skill")
        h.ev(msg(KBD, P.WL_KEYBOARD_EV_KEY, "uuuu", 9, 0, self.Q, 1))
        self.assertEqual((h.s.ovl_edit[0].key, h.s.ovl_edit[0].mode), (self.Q, "hold"))
        h.ev(msg(KBD, P.WL_KEYBOARD_EV_KEY, "uuuu", 10, 0, self.T, 1))
        self.assertEqual((h.s.ovl_edit[0].key, h.s.ovl_edit[0].mode), (self.Q, "quick"))
        self.assertIn("at once", h.s.ovl_msg)
        h.s._overlay_add("cancel")
        self.assertIn("cancel button", h.s.ovl_msg)

    def test_they_are_drawn(self):
        from palemu.session import controls_draw as cd
        controls = [cm.Control("skill", 0.75, 0.75, key=self.Q, mode="quick"),
                    cm.Control("cancel", 0.9, 0.25, key=BTN_RIGHT),
                    cm.Control("move", 0.2, 0.75, key=BTN_RIGHT, mode="toggle")]
        playing = cd.render_overlay(640, 360, 1.0, controls)
        editing = cd.render_overlay(640, 360, 1.0, controls, editing=True, selected=0)
        self.assertNotEqual(playing[0], editing[0])
        self.assertEqual(cd.control_at(controls, 320.0, 180.0, 640, 360), (2, "end"))     # the cross, shared
        self.assertEqual(cd.control_at(controls, 480.0, 270.0, 640, 360), (0, "start"))


def wp_palette(width):
    from palemu.session import controls_draw
    return controls_draw.palette_layout(width)


if __name__ == "__main__":
    unittest.main()
