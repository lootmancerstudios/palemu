# SPDX-License-Identifier: GPL-3.0-or-later
import json
import os
import tempfile
import unittest
from unittest import mock

from palemu import macrostore as ms
from palemu.session import wlproto as P
from palemu.session.proxy import common
from palemu.session.proxy.macros import MESSAGE_S
from palemu.session.wlproto import msg, parse
from tests.unit.test_proxy import KBD, PTR, S, Harness, args, fixed, wp
from tests.unit.test_sync import TOUCH, window

F3, ESC, A = 61, 1, 30


def clear_macros():
    for m in ms.list_all():
        ms.delete(m.id)


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.addCleanup(clear_macros)

    def test_round_trip(self):
        m = ms.Macro([(0, ["down", "p", "0.50000", "0.25000"]), (90, ["up", "p"]), (300, ["key", "30", "1"])],
                     name="Daily", app="com.example.game", repeat=3, pause_ms=500, speed=1.5, shortcut=F3)
        ms.save(m)
        back = ms.load(m.id)
        self.assertEqual(back.events, m.events)
        self.assertEqual((back.name, back.app, back.repeat, back.pause_ms, back.speed, back.shortcut),
                         ("Daily", "com.example.game", 3, 500, 1.5, F3))
        listed = ms.list_all()
        self.assertEqual([(x.id, x.length_ms()) for x in listed], [(m.id, 300)])
        self.assertEqual(ms.find("Daily").id, m.id)

    def test_a_shortcut_belongs_to_one_macro(self):
        a = ms.Macro([(0, ["up", "p"])], name="A", shortcut=F3, created="1")
        b = ms.Macro([(0, ["up", "p"])], name="B", created="2")
        ms.save(a)
        ms.save(b)
        ms.update(b.id, shortcut=F3)
        self.assertIsNone(ms.load(a.id).shortcut)
        self.assertEqual(ms.load(b.id).shortcut, F3)

    def test_bad_files_and_ids_are_refused(self):
        for text, line in (("name x\n0 up p\n2 up p\n1 up p", 4), ("0 rm -rf", 1), ("0 down ../x 50% 50%", 1),
                           ("name x\n\n0 down p 150% 50%", 3), ("0 key NOPE down", 1), ("speed 9", 1),
                           ("0 up p\nname late", 2), ("shortcut F12", 1)):
            with self.subTest(text=text), self.assertRaisesRegex(ms.MacroError, "^line {}: ".format(line)):
                ms.parse(text)
        for bad in ("../../x", "ABC", "", "0123456789abc"):
            with self.subTest(bad=bad), self.assertRaises(ms.MacroError):
                ms.path_for(bad)
        with self.assertRaises(ms.MacroError):
            ms.save(ms.Macro(name=""))

    def test_speed_goes_up_to_eight_times(self):
        self.assertEqual(ms.parse("speed 8\n0 up p").speed, 8.0)
        m = ms.Macro([(0, ["up", "p"])], name="Fast")
        ms.save(m)
        ms.update(m.id, speed=8.0)
        self.assertEqual(ms.load(m.id).speed, 8.0)
        self.assertIn("# 0.5 to 8", ms.dumps(ms.load(m.id)))
        with self.assertRaises(ms.MacroError):
            ms.update(m.id, speed=8.5)

    def test_text_is_written_to_be_edited_and_read_back(self):
        m = ms.Macro([(0, ["down", "p", "0.12345", "0.80000"]), (90, ["move", "p", "0.20000", "0.80000"]),
                      (120, ["up", "p"]), (400, ["key", "57", "1"]), (480, ["key", "57", "0"])],
                     name="Daily # rewards", repeat=0, pause_ms=1500, speed=0.5)
        text = ms.dumps(m)
        self.assertIn("0.000     down  p      12.345%   80.000%", text)
        self.assertIn("0.400     key   SPACE down", text)
        back = ms.parse(text)
        self.assertEqual(back.events, m.events)
        self.assertEqual((back.name, back.repeat, back.pause_ms, back.speed), ("Daily # rewards", 0, 1500, 0.5))

    def test_hand_written_steps(self):
        m = ms.parse("name By hand\n# a note\n1 tap 25% 40%   # the button\n+0.5 swipe 50% 80% 50% 20% 0.064\n"
                     "+1 press space 0.2\n4.000 key a down\n4.010 key A up\n")
        ops = [(t, w[0]) for t, w in m.events]
        self.assertEqual(ops[:2], [(1000, "down"), (1050, "up")])                   # a tap: 50 ms
        swipe = [(t, w) for t, w in m.events if 1500 <= t <= 1564]
        self.assertEqual(swipe[0][1][2:], ["0.50000", "0.80000"])
        self.assertEqual(swipe[-1], (1564, ["up", "h"]))
        self.assertIn((2500, ["key", "57", "1"]), m.events)
        self.assertIn((2700, ["key", "57", "0"]), m.events)
        self.assertEqual(m.events[-2:], [(4000, ["key", "30", "1"]), (4010, ["key", "30", "0"])])

    HAND = ("# my own note\nname      Daily #1\nrepeat    3            # how many times\nSpeed 2\n\n"
            "0.000     down  p      50%   80%   # the button\n+0.090    up    p\n2.000     tap   25%    40%\n")

    def test_changing_the_settings_keeps_notes_and_steps_as_written(self):
        m = ms.parse(self.HAND)
        ms.save(m, self.HAND)
        ms.update(m.id, repeat=12, speed=1.5, pause_ms=500)
        text = ms.file_text(m.id)
        for line in ("# my own note", "name      Daily #1", "repeat    12           # how many times", "Speed 1.5",
                     "pause     0.5", "0.000     down  p      50%   80%   # the button", "+0.090    up    p",
                     "2.000     tap   25%    40%"):
            self.assertIn(line, text.splitlines())
        back = ms.load(m.id)
        self.assertEqual((back.name, back.repeat, back.speed, back.pause_ms), ("Daily #1", 12, 1.5, 500))
        self.assertEqual(back.events, m.events)

    def test_a_macro_that_loses_its_shortcut_keeps_its_file_too(self):
        m = ms.parse(self.HAND)
        ms.save(m, self.HAND)
        ms.update(m.id, shortcut=F3)
        self.assertEqual(ms.load(m.id).shortcut, F3)
        other = ms.Macro([(0, ["up", "p"])], name="B", shortcut=F3)
        ms.save(other)
        self.assertIsNone(ms.load(m.id).shortcut)
        self.assertIn("50%   80%   # the button", ms.file_text(m.id))

    def test_settings_a_file_doesnt_have_come_before_its_steps(self):
        text = "0 tap 5% 5%\n+0.1 tap 6% 6%\n"
        m = ms.parse(text)
        m.name, m.repeat = "New", 2
        lines = ms.edited(text, m).splitlines()
        self.assertEqual(lines[-2:], text.splitlines())
        self.assertEqual((ms.parse("\n".join(lines)).name, ms.parse("\n".join(lines)).repeat), ("New", 2))

    def test_a_broken_file_is_listed_with_its_error(self):
        os.makedirs(ms.macros_dir(), exist_ok=True)
        mid = ms.new_id()
        with open(ms.path_for(mid), "w") as f:
            f.write("name Half typed\n1 tap 50%\n")
        listed = [m for m in ms.list_all() if m.id == mid][0]
        self.assertIn("line 2", listed.error)
        self.assertIsNone(ms.load(mid))
        self.assertIsNone(ms.find("Half typed"))


class MacroTest(unittest.TestCase):
    def setUp(self):
        self.run_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.run_dir.cleanup)
        env = mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": self.run_dir.name})
        env.start()
        self.addCleanup(env.stop)
        os.makedirs(os.path.join(self.run_dir.name, "palemu", "3"))
        self.h = window(Harness(zoom="50"), "3")
        self.h.s.cfg.sync_members = []
        self.h.s.cfg.app = "com.example.game"
        self.h.ev(msg(KBD, P.WL_KEYBOARD_EV_ENTER, "uoa", 1, S, b""))
        self.addCleanup(common.FOCUSED.clear)
        self.addCleanup(clear_macros)
        self.clock = [100.0]
        p = mock.patch.object(wp.time, "monotonic", lambda: self.clock[0])
        p.start()
        self.addCleanup(p.stop)

    def state(self):
        with open(os.path.join(self.run_dir.name, "palemu", "3", "macro-state")) as f:
            return json.load(f)

    def record_a_click_and_a_key(self):
        h = self.h
        h.s.macro_command(["record"])
        self.assertTrue(self.state()["recording"])
        self.clock[0] += 2.0                                                   # idle before the first event
        h.ev(msg(PTR, P.WL_POINTER_EV_ENTER, "uoff", 5, S, fixed(320.0), fixed(90.0)),
             msg(PTR, P.WL_POINTER_EV_BUTTON, "uuuu", 6, 0, P.BTN_LEFT, 1))
        self.clock[0] += 0.1
        h.ev(msg(PTR, P.WL_POINTER_EV_BUTTON, "uuuu", 7, 0, P.BTN_LEFT, 0))
        self.clock[0] += 0.3
        h.ev(msg(KBD, P.WL_KEYBOARD_EV_KEY, "uuuu", 8, 0, A, 1))
        self.clock[0] += 0.05
        h.ev(msg(KBD, P.WL_KEYBOARD_EV_KEY, "uuuu", 9, 0, A, 0))
        h.s.macro_command(["stop"])
        state = self.state()
        self.assertFalse(state["recording"])
        h.s2c.out.clear()
        return ms.load(state["saved"])

    def ticks(self, seconds):
        out = []
        for _ in range(int(seconds / 0.02)):
            self.clock[0] += 0.02
            self.h.s.tick()
            out += parse(bytes(self.h.s2c.out))
            self.h.s2c.out.clear()
        return out

    def downs(self, out):
        return [args(p, "uuoiff") for o, op, p in out if o == TOUCH and op == P.WL_TOUCH_EV_DOWN]

    def test_record_saves_a_dated_macro_for_the_game(self):
        m = self.record_a_click_and_a_key()
        self.assertEqual([w[0] for t, w in m.events], ["down", "up", "key", "key"])
        self.assertEqual(m.events[0][0], 0)                                    # the idle start is trimmed
        self.assertAlmostEqual(m.events[2][0], 400, delta=2)
        self.assertEqual(m.app, "com.example.game")
        self.assertTrue(m.name)
        self.assertEqual(self.h.events[-1], "macro saved " + m.id)

    def test_the_saved_message_goes_away(self):
        """The Macros window's Stop saves the recording and then stops any playing: the message's
        time must survive that second step, or "Saved" stays on the picture for good."""
        m = self.record_a_click_and_a_key()
        self.assertEqual(self.h.s.macro_status(), "Saved “{}”".format(m.name))
        self.ticks(MESSAGE_S - 0.5)
        self.assertTrue(self.h.s.macro_status())
        self.ticks(1.0)
        self.assertIsNone(self.h.s.macro_status())

    def test_play_by_id_then_it_is_done(self):
        m = self.record_a_click_and_a_key()
        h = self.h
        h.s.macro_command(["play", m.id])
        self.assertEqual(self.state()["playing"], m.id)
        out = self.ticks(1.0)
        self.assertEqual(len(self.downs(out)), 1)
        self.assertAlmostEqual(P.fixed_to_float(self.downs(out)[0][4]), 640.0, delta=1)
        keys = [args(p, "uuuu")[2:] for o, op, p in out if o == KBD and op == P.WL_KEYBOARD_EV_KEY]
        self.assertEqual(keys, [[A, 1], [A, 0]])
        self.assertIsNone(h.s.mac_play)
        self.assertIsNone(self.state()["playing"])
        self.assertEqual(h.s.fingers, {})

    def test_a_command_can_say_how_often_this_once(self):
        m = self.record_a_click_and_a_key()
        for word, runs in (("5", 5), ("loop", 0), ("x", m.repeat), (str(ms.MAX_REPEAT + 1), m.repeat), ("\u00b2", m.repeat)):
            self.h.s.macro_command(["play", m.id, word])
            self.assertEqual(self.h.s.mac_play["macro"].repeat, runs, word)
        self.assertEqual(ms.load(m.id).repeat, m.repeat)         # the macro itself stays as it was

    def test_repeat_pause_and_speed(self):
        m = self.record_a_click_and_a_key()
        ms.update(m.id, repeat=3, pause_ms=200, speed=2.0)
        self.h.s.macro_play(m.id)
        out = self.ticks(0.3)                                    # one run is 450 ms at 1x: 225 at 2x
        self.assertEqual(len(self.downs(out)), 1)
        out = self.ticks(2.0)
        self.assertEqual(len(self.downs(out)), 2)                # the other two, after their pauses
        self.assertIsNone(self.h.s.mac_play)

    def fine_ticks(self, seconds, step=0.001):
        """[(ms since the start, touch ops played then)], stepping a millisecond at a time."""
        out, start = [], self.clock[0]
        for _ in range(int(seconds / step)):
            self.clock[0] += step
            self.h.s.tick()
            sent = parse(bytes(self.h.s2c.out))
            ops = [op for o, op, p in sent if o == TOUCH and op != P.WL_TOUCH_EV_FRAME]
            self.h.s2c.out.clear()
            if ops:
                out.append((round((self.clock[0] - start) * 1000), ops))
        return out

    def test_at_eight_times_a_tap_still_lasts_a_frame(self):
        down, up = ["down", "h", "0.50000", "0.50000"], ["up", "h"]
        m = ms.Macro([(0, down), (50, up), (100, down), (150, up)], name="Fast", speed=8.0)
        ms.save(m)
        self.h.s.macro_play(m.id)
        played = self.fine_ticks(0.2)
        self.assertEqual([ops for t, ops in played], [[P.WL_TOUCH_EV_DOWN], [P.WL_TOUCH_EV_UP]] * 2)
        times = [t for t, ops in played]
        for before, after in zip(times, times[1:]):              # each a frame after the one before
            self.assertGreaterEqual(after - before, 16)
        self.assertLess(times[-1], 60)                           # 150 ms of macro, in well under that
        self.assertIsNone(self.h.s.mac_play)
        self.assertEqual(self.h.s.fingers, {})

    def test_moves_that_fall_in_one_step_are_one_move(self):
        events = [(0, ["down", "h", "0.10000", "0.50000"])]
        events += [(t, ["move", "h", "{:.5f}".format(0.1 + t / 100), "0.50000"]) for t in range(1, 11)]
        events += [(500, ["up", "h"])]
        m = ms.Macro(events, name="Drag")
        ms.save(m)
        self.h.s.macro_play(m.id)
        out = self.ticks(0.1)
        moves = [args(p, "uiff") for o, op, p in out if o == TOUCH and op == P.WL_TOUCH_EV_MOTION]
        self.assertEqual(len(moves), 1)
        self.assertAlmostEqual(P.fixed_to_float(moves[0][2]), 0.2 * 1280, delta=2)   # the last place

    def test_shortcut_plays_and_stops_esc_stops(self):
        m = self.record_a_click_and_a_key()
        ms.update(m.id, shortcut=F3, repeat=0)
        h = self.h
        self.assertEqual(h.ev(msg(KBD, P.WL_KEYBOARD_EV_KEY, "uuuu", 10, 0, F3, 1)), [])
        self.assertEqual(h.ev(msg(KBD, P.WL_KEYBOARD_EV_KEY, "uuuu", 11, 0, F3, 0)), [])
        self.assertGreaterEqual(len(self.downs(self.ticks(3.0))), 2)        # until stopped
        h.ev(msg(KBD, P.WL_KEYBOARD_EV_KEY, "uuuu", 12, 0, F3, 1))
        self.assertIsNone(h.s.mac_play)
        h.s.macro_play(m.id)
        self.assertEqual(h.ev(msg(KBD, P.WL_KEYBOARD_EV_KEY, "uuuu", 13, 0, ESC, 1)), [])
        self.assertIsNone(h.s.mac_play)
        self.assertEqual(h.s.fingers, {})

    def test_f_keys_without_a_macro_are_android_s(self):
        out = self.h.ev(msg(KBD, P.WL_KEYBOARD_EV_KEY, "uuuu", 10, 0, F3, 1))
        self.assertEqual([o for o, op, p in out], [KBD])

    def test_a_macro_plays_on_its_sync_group_without_focus(self):
        m = self.record_a_click_and_a_key()
        h, sent = self.h, []
        h.s.cfg.sync_members, h.s.cfg.sync_send = ["3", "4"], sent.append
        h.ev(msg(KBD, 2, "uo", 20, S))                           # the Macros window took the focus
        h.s.macro_play(m.id)
        self.ticks(1.0)
        self.assertEqual([line.split()[2] for line in sent], ["down", "up", "key", "key"])


if __name__ == "__main__":
    unittest.main()
