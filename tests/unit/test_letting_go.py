# SPDX-License-Identifier: GPL-3.0-or-later
"""What is held down is let go of, once: on this device, on the ones that follow it, and for the
session, whatever ends it."""
import os
import unittest
from unittest import mock

from palemu import controlmap as cm
from palemu import macrostore as ms
from palemu.session import wlproto as P
from palemu.session.proxy import common, connection
from palemu.session.wlproto import msg
from tests.unit.test_controls import SPACE, TOUCH, ControlsBase
from tests.unit.test_proxy import KBD, PTR, S, SEAT, TL, V0, XS, Harness, fixed, wp

A, F11, ESC = 30, 87, 1


class LetGoBase(ControlsBase):
    def setUp(self):
        super().setUp()
        self.addCleanup(common.FOCUSED.clear)
        self.sent = []
        self.h.s.cfg.sync_members, self.h.s.cfg.sync_send = ["3", "4"], self.sent.append

    def play(self, *events, **kw):
        """A macro that holds what events put down until it ends or is stopped."""
        m = ms.Macro(list(events), name="Hold", **kw)
        with mock.patch.object(ms, "load", lambda mid: m):
            self.assertTrue(self.h.s.macro_play("0123456789ab"))
        self.run_ticks(5)

    def lose_focus(self):
        self.h.ev(msg(KBD, P.WL_KEYBOARD_EV_LEAVE, "uo", 6, S))

    def lines(self, op):
        return [line.split()[2:] for line in self.sent if line.split()[2] == op]


class MacroOnTheGroupTest(LetGoBase):
    HOLD = [(0, ["down", "h", "0.5", "0.5"]), (0, ["key", str(A), "1"]), (60000, ["up", "h"])]

    def assert_let_go_once(self):
        self.assertEqual(len(self.lines("up")), 1)
        self.assertEqual(self.lines("key"), [["key", str(A), "1"], ["key", str(A), "0"]])
        self.assertEqual(self.lines("lift"), [])
        self.assertEqual(self.h.s.fingers, {})

    def test_stopped_while_another_window_has_the_focus(self):
        self.lose_focus()
        self.play(*self.HOLD)
        self.h.s.macro_stop()
        self.assert_let_go_once()

    def test_stopped_in_the_window_in_front(self):
        self.play(*self.HOLD)
        self.h.s.macro_stop()
        self.assert_let_go_once()

    def test_one_that_ends_with_something_held(self):
        self.lose_focus()
        self.play(*self.HOLD[:2])
        self.run_ticks(5)
        self.assertIsNone(self.h.s.mac_play)
        self.assert_let_go_once()

    def test_the_window_going(self):
        self.lose_focus()
        self.play(*self.HOLD)
        out = self.h.req(msg(TL, P.XDG_TOPLEVEL_DESTROY))
        self.assertIn((TL, P.XDG_TOPLEVEL_DESTROY), [(o, op) for o, op, _ in out])
        self.assert_let_go_once()
        self.assertEqual(self.h.events[-1], "macro running 0")


class ConnectionGoneTest(LetGoBase):
    def test_everything_is_let_go_and_the_session_hears(self):
        s = self.h.s
        self.use(cm.Control("tap", 0.5, 0.5, key=SPACE), cm.Control("walk", 0.9, 0.1, r=0.06, keys=[103, 105, 108, 106]))
        self.key(SPACE, 1)
        self.key(103, 1)
        s.hold_start("voice")
        self.play((0, ["down", "h", "0.5", "0.5"]), (60000, ["up", "h"]))
        self.h.events.clear()
        s.close()
        self.assertEqual(sorted(self.h.events), ["action voice cancel", "focus 0", "macro running 0", "walk 0 0 0"])
        self.assertEqual((len(self.lines("down")), len(self.lines("up")), self.lines("lift")), (2, 2, []))

    def test_a_drag_is_lifted_on_the_followers(self):
        self.h.s.sync_ptr = True
        self.h.s.close()
        self.assertEqual(self.sent, ["sync 3 lift"])

    def test_nothing_is_drawn_for_a_window_that_is_gone(self):
        h = Harness(zoom="50", frame=True)
        h.setup_globals(frame_globals=True)
        h.create_window()
        h.req(msg(V0, P.WP_VIEWPORT_SET_DESTINATION, "ii", 1280, 720), msg(S, P.WL_SURFACE_COMMIT))
        h.s.hold_start("voice")
        fds = h.c2s.fds[:]
        self.addCleanup(lambda: [os.close(fd) for fd in fds])
        h.s.close()
        self.assertEqual(h.c2s.fds, fds)              # one queued now would never be closed
        self.assertIn("action voice cancel", h.events)

    def test_the_pill_goes_with_the_window(self):
        h = Harness(zoom="50", frame=True)
        h.setup_globals(frame_globals=True)
        h.create_window()
        h.req(msg(V0, P.WP_VIEWPORT_SET_DESTINATION, "ii", 1280, 720), msg(S, P.WL_SURFACE_COMMIT))
        self.addCleanup(lambda: [os.close(fd) for fd in h.c2s.fds])
        f = h.s.window.frame
        h.s.hold_start("voice")
        out = [(o, op) for o, op, _ in h.req(msg(TL, P.XDG_TOPLEVEL_DESTROY))]
        self.assertIn((f["voice"], P.WL_SURFACE_DESTROY), out)
        self.assertIn((f["voice_sub"], P.WL_SUBSURFACE_DESTROY), out)
        self.assertIn("action voice cancel", h.events)
        self.assertFalse(h.s.voice_on)


class TouchCancelTest(LetGoBase):
    """The compositor takes a touch over (a gesture of its own): there is no release to pass on."""

    def setUp(self):
        super().setUp()
        self.h.ev(msg(TOUCH, P.WL_TOUCH_EV_DOWN, "uuoiff", 5, 1, S, 0, fixed(10.0), fixed(10.0)),
                  msg(TOUCH, P.WL_TOUCH_EV_FRAME))
        self.use(cm.Control("tap", 0.5, 0.5, key=SPACE))
        self.key(SPACE, 1)

    def test_followers_let_go_once(self):
        self.h.ev(msg(TOUCH, P.WL_TOUCH_EV_CANCEL))
        self.assertEqual(self.lines("up"), [["up", "t0"], ["up", "f8"]])
        self.key(SPACE, 0)
        self.lose_focus()
        self.assertEqual((len(self.lines("up")), self.lines("lift")), (2, []))

    def test_a_macro_being_recorded_has_their_end(self):
        s = self.h.s
        s.mac_rec = {"start": 100.0, "wall": 0, "events": [], "down": {"t0", "f8"}}
        self.h.ev(msg(TOUCH, P.WL_TOUCH_EV_CANCEL))
        self.assertEqual([w for _t, w in s.mac_rec["events"]], [["up", "t0"], ["up", "f8"]])
        self.assertEqual(s.mac_rec["down"], set())


class KeptKeyTest(LetGoBase):
    """F11 and Esc, whose release may go to another window."""

    def test_the_next_press_starts_afresh(self):
        self.h.s.swallowed_keys.add(ESC)           # pressed here, let go elsewhere
        out = self.key(ESC, 1) + self.key(ESC, 0)
        self.assertEqual([op for o, op, _ in out if o == KBD], [P.WL_KEYBOARD_EV_KEY] * 2)

    def test_one_let_go_after_coming_back_stays_ours(self):
        with mock.patch.object(self.h.s, "toggle_fullscreen"):
            self.key(F11, 1)
        self.lose_focus()
        self.h.ev(msg(KBD, P.WL_KEYBOARD_EV_ENTER, "uoa", 7, S, b""))
        self.assertEqual(self.key(F11, 0), [])


class FrameButtonsTest(unittest.TestCase):
    """The frame's buttons act when they are let go over, and only then."""

    def setUp(self):
        self.h = h = Harness(zoom="50", frame=True)
        h.setup_globals(frame_globals=True)
        h.create_window()
        h.req(msg(V0, P.WP_VIEWPORT_SET_DESTINATION, "ii", 1280, 720),
              msg(XS, P.XDG_SURFACE_SET_WINDOW_GEOMETRY, "iiii", 0, 0, 1280, 720))
        h.req(msg(S, P.WL_SURFACE_COMMIT))
        h.s.set_zoom(1)                                    # every button fits
        self.addCleanup(lambda: [os.close(fd) for fd in h.c2s.fds])
        self.f = h.s.window.frame

    def click(self, part, down, up):
        with mock.patch.object(self.h.s, "do_action") as act:
            self.h.ev(msg(PTR, P.WL_POINTER_EV_ENTER, "uoff", 9, self.f[part], *map(fixed, down)),
                      msg(PTR, P.WL_POINTER_EV_BUTTON, "uuuu", 10, 0, P.BTN_LEFT, 1),
                      msg(PTR, P.WL_POINTER_EV_MOTION, "uff", 0, *map(fixed, up)),
                      msg(PTR, P.WL_POINTER_EV_BUTTON, "uuuu", 11, 0, P.BTN_LEFT, 0))
        self.assertIsNone(self.h.s.pressed)
        return [c.args[0] for c in act.call_args_list]

    def middle(self, action):
        (y0, y1), = [(a, b) for x, a, b in wp.fr.toolbar_layout(self.f["sizes"]["toolbar"][1]) if x == action]
        return (y0 + y1) / 2

    def test_a_toolbar_button(self):
        y = self.middle("restart")
        self.assertEqual(self.click("toolbar", (20.0, y), (22.0, y + 3)), ["restart"])
        self.assertEqual(self.click("toolbar", (20.0, y), (38.0, y)), ["restart"])   # under the resize edge
        for up in ((-1.0, y), (-300.0, y), (41.0, y), (20.0, y + 36)):
            with self.subTest(up=up):
                self.assertEqual(self.click("toolbar", (20.0, y), up), [])

    def test_a_title_bar_button(self):
        width = self.f["sizes"]["title"][0]
        close = width - 16.0
        self.assertEqual(self.click("title", (close, 16.0), (close, 16.0)), ["close"])
        for up in ((close, 33.0), (close, 400.0), (close, -1.0), (width + 1.0, 16.0), (100.0, 16.0)):
            with self.subTest(up=up):
                self.assertEqual(self.click("title", (close, 16.0), up), [])

    def test_the_mic(self):
        y = self.middle("voice")
        for x, said in ((-300.0, "cancel"), (38.0, "finish")):
            self.click("toolbar", (20.0, y), (x, y))
            self.assertEqual(self.h.events[-1], "action voice " + said)
            self.assertFalse(self.h.s.voice_on)

    def test_a_finger_dragged_off(self):
        h, y = self.h, self.middle("restart")
        h.req(msg(SEAT, P.WL_SEAT_GET_TOUCH, "n", TOUCH))
        for x, acts in ((20.0, 1), (-50.0, 0)):
            with mock.patch.object(h.s, "do_action") as act:
                h.ev(msg(TOUCH, P.WL_TOUCH_EV_DOWN, "uuoiff", 5, 1, self.f["toolbar"], 0, fixed(20.0), fixed(y)),
                     msg(TOUCH, P.WL_TOUCH_EV_MOTION, "uiff", 2, 0, fixed(x), fixed(y)),
                     msg(TOUCH, P.WL_TOUCH_EV_UP, "uui", 6, 3, 0))
            self.assertEqual(act.call_count, acts)

    def test_the_title_bar_still_moves_the_window(self):
        self.h.server_out()
        self.click("title", (100.0, 10.0), (500.0, 300.0))
        self.assertEqual([op for o, op, _ in self.h.server_out() if o == TL], [P.XDG_TOPLEVEL_MOVE])


class ClosingOrderTest(unittest.TestCase):
    def test_a_failure_while_letting_go_still_frees_the_rest(self):
        h = Harness(zoom="50")
        h.setup_globals()
        h.create_window()
        fd = os.open(os.devnull, os.O_RDONLY)
        h.s.dmabuf_planes = {1: [(fd, 0, 0, 0)]}
        with mock.patch.object(h.s, "controls_release", side_effect=RuntimeError("odd")), \
                mock.patch.object(connection.sys, "stderr"):
            h.s.close()
        self.assertRaises(OSError, os.fstat, fd)


if __name__ == "__main__":
    unittest.main()
