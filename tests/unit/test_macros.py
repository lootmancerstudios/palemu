# SPDX-License-Identifier: GPL-3.0-or-later
import os
import unittest
from unittest import mock

from palemu import macrostore as ms
from palemu.session import wlproto as P
from palemu.session.proxy import common
from palemu.session.wlproto import msg, parse
from tests.unit.test_proxy import KBD, PTR, S, Harness, args, fixed, wp
from tests.unit.test_sync import TOUCH, window

F1, ESC, A = 59, 1, 30
SHIFT = 1               # xkb modifier mask


class StoreTest(unittest.TestCase):
    def test_round_trip(self):
        m = ms.Macro([(0, ["down", "p", "0.50000", "0.25000"]), (90, ["up", "p"]), (300, ["key", "30", "1"])])
        back = ms.parse(ms.dumps({3: m}))
        self.assertEqual(back[3].events, m.events)
        self.assertEqual(ms.key_slot(F1), 1)
        self.assertIsNone(ms.key_slot(88))                                  # F12 is the controls'

    def test_bad_files_are_refused(self):
        for doc in ('{"version": 1, "macros": {"11": {"events": []}}}',
                    '{"version": 1, "macros": {"1": {"events": [[50, "up", "p"], [10, "up", "p"]]}}}',
                    '{"version": 1, "macros": {"1": {"events": [[0, "rm", "-rf"]]}}}',
                    '{"version": 1, "macros": {"1": {"events": [[0, "down", "../x", 0.5, 0.5]]}}}',
                    '{"version": 1, "macros": {"1": {"events": [[0, "down", "p", 1.5, 0.5]]}}}',
                    '{"version": 1, "macros": {"1": {"events": [[0, "key", 9999, 1]]}}}'):
            with self.subTest(doc=doc), self.assertRaises(ms.MacroError):
                ms.parse(doc)


class MacroTest(unittest.TestCase):
    def setUp(self):
        self.h = window(Harness(zoom="50"), "3")
        self.h.s.cfg.sync_members = []
        self.h.ev(msg(KBD, P.WL_KEYBOARD_EV_ENTER, "uoa", 1, S, b""))
        self.addCleanup(common.FOCUSED.clear)
        self.clock = [100.0]
        p = mock.patch.object(wp.time, "monotonic", lambda: self.clock[0])
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(lambda: os.path.exists(ms.path_for("default")) and os.unlink(ms.path_for("default")))

    def record_a_click_and_a_key(self):
        h = self.h
        h.s.do_action("macro")
        self.assertTrue(h.s.mac_rec)
        self.clock[0] += 2.0                                                   # idle time before the first event
        h.ev(msg(PTR, P.WL_POINTER_EV_ENTER, "uoff", 5, S, fixed(320.0), fixed(90.0)),
             msg(PTR, P.WL_POINTER_EV_BUTTON, "uuuu", 6, 0, P.BTN_LEFT, 1))
        self.clock[0] += 0.1
        h.ev(msg(PTR, P.WL_POINTER_EV_BUTTON, "uuuu", 7, 0, P.BTN_LEFT, 0))
        self.clock[0] += 0.3
        h.ev(msg(KBD, P.WL_KEYBOARD_EV_KEY, "uuuu", 8, 0, A, 1))
        self.clock[0] += 0.05
        h.ev(msg(KBD, P.WL_KEYBOARD_EV_KEY, "uuuu", 9, 0, A, 0))
        h.s.do_action("macro")
        self.assertIsNone(h.s.mac_rec)
        self.assertEqual(h.events[-1], "macro saved default 1")
        h.s2c.out.clear()


    def ticks(self, seconds):
        out = []
        for _ in range(int(seconds / 0.02)):
            self.clock[0] += 0.02
            self.h.s.tick()
            out += parse(bytes(self.h.s2c.out))
            self.h.s2c.out.clear()
        return out

    def test_record_then_play_with_f1(self):
        self.record_a_click_and_a_key()
        m = ms.load("default")[1]
        self.assertEqual([w[0] for t, w in m.events], ["down", "up", "key", "key"])
        self.assertEqual(m.events[0][0], 0)                                    # the idle start is trimmed
        self.assertAlmostEqual(m.events[2][0], 400, delta=2)
        h = self.h
        self.assertEqual(h.ev(msg(KBD, P.WL_KEYBOARD_EV_KEY, "uuuu", 10, 0, F1, 1)), [])   # F1 is the macro's
        self.assertEqual(h.ev(msg(KBD, P.WL_KEYBOARD_EV_KEY, "uuuu", 11, 0, F1, 0)), [])
        out = self.ticks(1.0)
        downs = [args(p, "uuoiff") for o, op, p in out if o == TOUCH and op == P.WL_TOUCH_EV_DOWN]
        self.assertEqual(len(downs), 1)
        self.assertAlmostEqual(P.fixed_to_float(downs[0][4]), 640.0, delta=1)
        keys = [args(p, "uuuu")[2:] for o, op, p in out if o == KBD and op == P.WL_KEYBOARD_EV_KEY]
        self.assertEqual(keys, [[A, 1], [A, 0]])
        self.assertIsNone(h.s.mac_play)
        self.assertEqual(h.s.fingers, {})

    def test_shift_loops_and_esc_stops(self):
        self.record_a_click_and_a_key()
        h = self.h
        h.ev(msg(KBD, 4, "uuuuu", 2, SHIFT, 0, 0, 0))
        h.ev(msg(KBD, P.WL_KEYBOARD_EV_KEY, "uuuu", 10, 0, F1, 1))
        out = self.ticks(3.5)
        self.assertGreaterEqual([op for o, op, p in out if o == TOUCH].count(P.WL_TOUCH_EV_DOWN), 2)
        self.assertTrue(h.s.mac_play)
        self.assertEqual(h.ev(msg(KBD, P.WL_KEYBOARD_EV_KEY, "uuuu", 11, 0, ESC, 1)), [])
        self.assertIsNone(h.s.mac_play)
        self.assertEqual(h.s.fingers, {})

    def test_f_keys_without_a_macro_are_android_s(self):
        out = self.h.ev(msg(KBD, P.WL_KEYBOARD_EV_KEY, "uuuu", 10, 0, F1 + 1, 1))
        self.assertEqual([o for o, op, p in out], [KBD])

    def test_a_macro_on_the_leader_plays_on_the_group(self):
        self.record_a_click_and_a_key()
        h, sent = self.h, []
        h.s.cfg.sync_members, h.s.cfg.sync_send = ["3", "4"], sent.append
        h.s.macro_play(1)
        self.ticks(1.0)
        self.assertEqual([line.split()[2] for line in sent], ["down", "up", "key", "key"])


if __name__ == "__main__":
    unittest.main()
