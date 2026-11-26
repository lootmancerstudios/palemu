# SPDX-License-Identifier: GPL-3.0-or-later
import json
import os
import tempfile
import unittest

from palemu import controlmap as cm
from palemu import macrostore as ms
from palemu.cli import transfer as cli
from palemu.session import wlproto as P
from palemu.session.wlproto import msg
from tests.unit.test_controls import ControlsBase, OverlayTest
from tests.unit.test_macros import clear_macros
from tests.unit.test_proxy import KBD, PTR, S, fixed

G, T, A = 34, 20, 30
KEYBOARD_LEAVE = 2                      # wl_keyboard.leave
GAME = "com.example.game"


def tap_macro(name="Daily", app=GAME, **kw):
    m = ms.Macro([(0, ["down", "h", "0.50000", "0.50000"]), (50, ["up", "h"]),
                  (100, ["key", str(A), "1"]), (150, ["key", str(A), "0"])], name=name, app=app, **kw)
    ms.save(m)
    return m


class MacroControlTest(ControlsBase):
    def setUp(self):
        super().setUp()
        self.addCleanup(clear_macros)
        self.m = tap_macro()

    def control(self, **kw):
        return cm.Control("macro", 0.5, 0.3, key=G, **{"macro": self.m.id, "mode": "toggle", **kw})

    def test_profile_round_trip(self):
        d = self.control().to_json()
        self.assertEqual((d["key"], d["macro"], d["mode"]), ("KEY_G", self.m.id, "toggle"))
        self.assertEqual(cm.control_from_json(json.loads(json.dumps(d))).to_json(), d)
        unset = cm.control_from_json({"type": "macro", "x": 0.5, "y": 0.5})
        self.assertEqual((unset.macro, unset.mode, unset.to_json()["macro"]), ("", "toggle", None))
        for bad in ({"macro": "../../etc"}, {"macro": 7}, {"macro": "ABCDEF012345"}, {"mode": "sometimes"}):
            with self.subTest(bad=bad), self.assertRaises(cm.ProfileError):
                cm.control_from_json({"type": "macro", "x": 0.5, "y": 0.5, **bad})

    def test_a_press_plays_it_and_the_next_stops_it(self):
        h = self.h
        ms.update(self.m.id, repeat=0)                               # until stopped
        self.use(self.control())
        out = self.key(G, 1) + self.key(G, 0)
        self.assertNotIn(KBD, [o for o, op, p in out])              # Android never sees the key
        self.assertEqual(h.s.mac_play["id"], self.m.id)
        out = self.run_ticks(60)
        self.assertGreaterEqual(len(self.touches(out, P.WL_TOUCH_EV_DOWN)), 1)
        self.assertIsNotNone(h.s.mac_play)                          # still going
        self.key(G, 1)
        self.key(G, 0)
        self.assertIsNone(h.s.mac_play)
        self.assertEqual(h.s.fingers, {})

    def test_played_once_it_ends_by_itself_and_plays_again(self):
        h = self.h
        self.use(self.control())
        self.key(G, 1)
        self.key(G, 0)
        self.assertEqual(len(self.touches(self.run_ticks(40), P.WL_TOUCH_EV_DOWN)), 1)
        self.assertIsNone(h.s.mac_play)
        self.key(G, 1)
        self.assertEqual(h.s.mac_play["id"], self.m.id)

    def test_held_it_plays_over_and_over_until_let_go(self):
        h = self.h
        ms.update(self.m.id, pause_ms=100)
        self.use(self.control(mode="hold"))
        self.key(G, 1)
        self.assertEqual(h.s.mac_play["macro"].repeat, 0)
        self.assertGreaterEqual(len(self.touches(self.run_ticks(60), P.WL_TOUCH_EV_DOWN)), 3)
        self.key(G, 0)
        self.assertIsNone(h.s.mac_play)
        self.assertEqual(h.s.fingers, {})
        self.assertEqual(self.touches(self.run_ticks(30), P.WL_TOUCH_EV_DOWN), [])

    def test_a_held_one_stops_when_the_window_loses_the_keyboard(self):
        h = self.h
        self.use(self.control(mode="hold"))
        self.key(G, 1)
        self.assertIsNotNone(h.s.mac_play)
        h.ev(msg(KBD, KEYBOARD_LEAVE, "uo", 20, S))
        self.assertIsNone(h.s.mac_play)
        self.assertIsNone(h.s.ctl_macro)

    def test_letting_go_leaves_another_macro_alone(self):
        h = self.h
        other = tap_macro("Other", repeat=0)
        self.use(self.control(mode="hold"))
        self.key(G, 1)
        h.s.macro_play(other.id)                                     # the Macros window started another
        self.key(G, 0)
        self.assertEqual(h.s.mac_play["id"], other.id)

    def test_one_whose_macro_is_gone_does_nothing(self):
        h = self.h
        for c in (self.control(macro="0123456789ab"), self.control(macro=""), self.control(macro="", mode="hold")):
            with self.subTest(c=c.to_json()):
                self.use(c)
                out = self.key(G, 1) + self.key(G, 0)
                self.assertNotIn(KBD, [o for o, op, p in out])      # the key is still the control's
                self.assertIsNone(h.s.mac_play)


class MacroControlEditorTest(unittest.TestCase):
    def setUp(self):
        OverlayTest.setUp(self)
        self.addCleanup(clear_macros)
        self.h.s.cfg.app = GAME
        self.b, self.a = tap_macro("Boss run"), tap_macro("Arena")
        self.any, self.other = tap_macro("Everywhere", app=None), tap_macro("Elsewhere", app="com.other.app")
        self.h.s.do_action("controls")

    def wheel(self, v):
        f = self.h.s.window.frame
        self.h.ev(msg(PTR, P.WL_POINTER_EV_ENTER, "uoff", 6, f["overlay"], fixed(320.0), fixed(300.0)),
                  msg(PTR, P.WL_POINTER_EV_AXIS, "uuf", 0, 0, fixed(v)))

    def test_the_palette_offers_it_and_the_wheel_picks_the_app_s_macros(self):
        s = self.h.s
        s._overlay_add("macro")
        c = s.ovl_edit[0]
        self.assertEqual((c.type, c.mode, c.macro), ("macro", "toggle", self.a.id))     # the first by name
        self.assertIn("Arena", s.ovl_msg)
        seen = [c.macro]
        for _ in range(3):
            self.wheel(15.0)
            seen.append(c.macro)
        self.assertEqual(seen, [self.a.id, self.b.id, self.any.id, self.a.id])          # never the other app's
        self.wheel(-15.0)
        self.assertEqual(c.macro, self.any.id)
        self.assertIn("Everywhere", s.ovl_msg)
        s._overlay_add("macro")
        self.assertEqual(s.ovl_edit[1].macro, self.a.id)            # the first no control plays yet

    def test_a_key_binds_it_and_t_switches_hold_and_toggle(self):
        h = self.h
        h.s._overlay_add("macro")
        c = h.s.ovl_edit[0]
        h.ev(msg(KBD, P.WL_KEYBOARD_EV_KEY, "uuuu", 9, 0, G, 1))
        self.assertEqual(c.key, G)
        h.ev(msg(KBD, P.WL_KEYBOARD_EV_KEY, "uuuu", 10, 0, T, 1))
        self.assertEqual((c.key, c.mode), (G, "hold"))
        self.assertIn("while held", h.s.ovl_msg)
        h.ev(msg(KBD, P.WL_KEYBOARD_EV_KEY, "uuuu", 11, 0, 28, 1))          # Enter saves
        self.addCleanup(os.unlink, cm.profile_path(GAME))
        self.assertEqual(cm.load(GAME)[0].to_json()["macro"], self.a.id)

    def test_with_no_macro_it_says_to_record_one(self):
        clear_macros()
        self.h.s._overlay_add("macro")
        self.assertEqual(self.h.s.ovl_edit[0].macro, "")
        self.assertIn("record a macro", self.h.s.ovl_msg)


class MacroControlImportTest(unittest.TestCase):
    def test_an_imported_profile_s_macro_control_plays_the_imported_macro(self):
        self.addCleanup(clear_macros)
        self.addCleanup(lambda: [os.unlink(cm.profile_path(n)) for n in cm.names()])
        m = tap_macro()
        cm.save(GAME, [cm.Control("macro", 0.5, 0.3, key=G, macro=m.id, mode="hold")])
        with tempfile.TemporaryDirectory() as tmp:
            extras = os.path.join(tmp, "extras.tar")
            self.assertEqual(cli.build_extras(extras), 2)
            os.unlink(cm.profile_path(GAME))                         # the other PC has neither
            ms.delete(m.id)
            self.assertEqual(cli.merge_extras(extras), (1, 1))
        new = ms.find("Daily")
        self.assertNotEqual(new.id, m.id)
        self.assertEqual(cm.load(GAME)[0].macro, new.id)

    def test_a_macro_already_here_is_the_one_it_plays(self):
        self.addCleanup(clear_macros)
        self.addCleanup(lambda: [os.unlink(cm.profile_path(n)) for n in cm.names()])
        m = tap_macro()
        cm.save(GAME, [cm.Control("macro", 0.5, 0.3, key=G, macro=m.id)])
        with tempfile.TemporaryDirectory() as tmp:
            extras = os.path.join(tmp, "extras.tar")
            cli.build_extras(extras)
            os.unlink(cm.profile_path(GAME))
            self.assertEqual(cli.merge_extras(extras), (1, 0))       # the macro is here already
        self.assertEqual(cm.load(GAME)[0].macro, m.id)


if __name__ == "__main__":
    unittest.main()
