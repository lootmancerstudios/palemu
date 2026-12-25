# SPDX-License-Identifier: GPL-3.0-or-later
"""Voice typing in the device window (session/proxy/voice.py, session/voice.py): the mic button
held, the pill, and the typing."""
import os
import threading
import time
import unittest
from unittest import mock

from palemu.session import voice_draw as vd
from palemu.session import voice as sv
from palemu.session import wlproto as P
from palemu.session.proxy import voice as pv
from palemu.session.wlproto import msg, parse
from tests.unit.test_proxy import KBD, PTR, S, V0, XS, Harness, fixed, wp

REG = 2


class MicButtonTest(unittest.TestCase):
    def setUp(self):
        self.h = h = Harness(zoom="50", frame=True)
        h.setup_globals(frame_globals=True)
        h.create_window()
        h.req(msg(V0, P.WP_VIEWPORT_SET_DESTINATION, "ii", 1280, 720),
              msg(XS, P.XDG_SURFACE_SET_WINDOW_GEOMETRY, "iiii", 0, 0, 1280, 720))
        h.req(msg(S, P.WL_SURFACE_COMMIT))
        self.addCleanup(self.close_fds)
        f = h.s.window.frame
        h.s.set_zoom(1)                                    # every button fits
        self.toolbar = f["toolbar"]
        (self.y0, self.y1), = [(a, b) for x, a, b in wp.fr.toolbar_layout(f["sizes"]["toolbar"][1]) if x == "voice"]

    def close_fds(self):
        for fd in self.h.c2s.fds:
            os.close(fd)

    def press(self, y=None):
        return self.h.ev(msg(PTR, P.WL_POINTER_EV_ENTER, "uoff", 9, self.toolbar, fixed(20.0),
                             fixed(y if y is not None else (self.y0 + self.y1) / 2)),
                         msg(PTR, P.WL_POINTER_EV_BUTTON, "uuuu", 10, 0, P.BTN_LEFT, 1))

    def release(self, y=None):
        return self.h.ev(msg(PTR, P.WL_POINTER_EV_MOTION, "uff", 0, fixed(20.0),
                             fixed(y if y is not None else (self.y0 + self.y1) / 2)),
                         msg(PTR, P.WL_POINTER_EV_BUTTON, "uuuu", 11, 0, P.BTN_LEFT, 0))

    def test_hold_and_let_go_over_it_types(self):
        self.press()
        self.assertEqual(self.h.events[-1], "action voice start")
        self.assertTrue(self.h.s.voice_on)
        self.assertEqual(self.h.s.voice_pill[0], "listening")
        self.release()
        self.assertEqual(self.h.events[-1], "action voice finish")
        self.assertFalse(self.h.s.voice_on)
        self.assertEqual(self.h.s.voice_pill[0], "working")

    def test_letting_go_elsewhere_cancels(self):
        self.press()
        self.release(y=self.y0 - 40)
        self.assertEqual(self.h.events[-1], "action voice cancel")
        self.assertIsNone(self.h.s.voice_pill)

    def test_esc_while_held_cancels_and_stays_out_of_android(self):
        self.press()
        out = self.h.ev(msg(KBD, P.WL_KEYBOARD_EV_KEY, "uuuu", 12, 0, P.KEY_ESC, 1),
                        msg(KBD, P.WL_KEYBOARD_EV_KEY, "uuuu", 13, 0, P.KEY_ESC, 0))
        self.assertEqual(out, [])
        self.assertEqual(self.h.events[-1], "action voice cancel")
        self.release()                                     # the button's release does nothing more
        self.assertEqual(self.h.events.count("action voice finish"), 0)

    def test_words_while_speaking_reach_the_pill(self):
        self.press()
        self.h.s.voice_line([b"partial", pv.encode("count me in").encode()])
        self.assertEqual(self.h.s.voice_pill, ("listening", "count me in"))
        self.h.s.voice_line([b"partial", b"not base64!"])
        self.assertEqual(self.h.s.voice_pill, ("listening", "count me in"))

    def test_the_pill_has_a_surface_of_its_own_and_moves_with_the_voice(self):
        h, f = self.h, self.h.s.window.frame
        self.assertIn("voice", f)
        clock = [100.0]
        with mock.patch.object(pv.time, "monotonic", lambda: clock[0]):
            self.press()
            h.c2s.out.clear()
            h.s.voice_line([b"look", b"glow"])
            h.s.voice_line([b"look", b"sparkles"])           # not a look: kept as it was
            h.s.voice_line([b"level", b"80"])
            clock[0] += pv.FRAME_S
            h.s.tick()
        self.assertEqual(h.s.voice_look, "glow")
        self.assertGreater(h.s.voice_level, 0)
        self.assertEqual(len(h.s.voice_levels), 1)
        drawn = [o for o, op, _ in parse(bytes(h.c2s.out)) if op == P.WL_SURFACE_COMMIT]
        self.assertIn(f["voice"], drawn)

    def test_an_error_while_held_isn_t_replaced_by_typing(self):
        self.press()
        self.h.s.voice_line([b"say", b"error", pv.encode("no recorder").encode()])
        self.release()
        self.assertEqual(self.h.s.voice_pill, ("error", "no recorder"))

    def test_typing_gives_up_when_no_answer_comes(self):
        clock = [100.0]
        with mock.patch.object(pv.time, "monotonic", lambda: clock[0]):
            self.press()
            self.release()
            clock[0] += pv.WORKING_MAX_S - 1
            self.h.s.tick()
            self.assertEqual(self.h.s.voice_pill[0], "working")
            clock[0] += 2
            self.h.s.tick()
            self.assertEqual(self.h.s.voice_pill[0], "error")
            clock[0] += pv.SHOW_S + 0.1
            self.h.s.tick()
        self.assertIsNone(self.h.s.voice_pill)

    def test_not_set_up_ends_at_once(self):
        self.press()
        self.h.s.voice_line([b"end"])
        self.assertFalse(self.h.s.voice_on)
        self.assertIsNone(self.h.s.voice_pill)

    def test_a_saying_is_shown_then_hidden(self):
        clock = [100.0]
        with mock.patch.object(pv.time, "monotonic", lambda: clock[0]):
            self.h.s.voice_line([b"say", b"quiet"])
            self.assertEqual(self.h.s.voice_pill[0], "quiet")
            clock[0] += pv.SHOW_S + 0.1
            self.h.s.tick()
        self.assertIsNone(self.h.s.voice_pill)


class PillTest(unittest.TestCase):
    def test_words_wrap_and_the_latest_show(self):
        import cairo
        cr = cairo.Context(cairo.ImageSurface(cairo.FORMAT_ARGB32, 1, 1))
        lines = vd.wrap(cr, "one two three four five six seven eight nine ten", 60, 12)
        self.assertGreater(len(lines), 2)
        self.assertEqual(" ".join(lines), "one two three four five six seven eight nine ten")

    def test_every_look_and_result_is_drawn(self):
        state = {"text": "count me in", "level": 0.6, "levels": (0.1, 0.5, 0.9), "held": 3.2, "phase": 1.0,
                 "title": "Typed", "extra": ""}
        for look in vd.LOOKS:
            for kind in ("listening", "working", "typed", "nobox"):
                with self.subTest(look=look, kind=kind):
                    data, w, h, _stride = vd.render(look, 540, 480, 1, dict(state, kind=kind))
                    self.assertEqual((w, h), (540, 480))
                    self.assertTrue(any(data))


class SessionSideTest(unittest.TestCase):
    def test_text_box(self):
        self.assertTrue(sv.text_box_open("  mServedInputConnection=RemoteInputConnectionImpl{a}\n"))
        self.assertFalse(sv.text_box_open("  mServedInputConnection=null\n"))
        self.assertIsNone(sv.text_box_open("nothing about it"))

    def test_input_text_word(self):
        # input turns %s into a space; a % before anything else is typed as itself
        self.assertEqual(sv.input_text_word("100% sure"), "100%%ssure")
        self.assertEqual(sv.input_text_word("it's; rm -rf"), "'it'\"'\"'s;%srm%s-rf'")

    def test_plain_text(self):
        self.assertEqual(sv.plain_text("Café “déjà vu” — it’s fine…"), 'Cafe "deja vu" - it\'s fine...')
        self.assertEqual(sv.plain_text("  two\nlines  "), "two lines")
        self.assertIsNone(sv.plain_text("你好"))
        self.assertIsNone(sv.plain_text(""))
        self.assertEqual(len(sv.plain_text("a" * 5000)), sv.TEXT_MAX)

    def typing(self, dump="mServedInputConnection=RemoteInputConnectionImpl{x}", text="olá gg", enter=False,
               sync=False, members=(), typed=True):
        s = type("S", (sv.VoiceMixin,), {})()
        s.iid, s.adb_serial, adb, lines, sent = "4", "palemu-veo:5555", [], [], []
        s.adb_ok = lambda args: adb.append(args) or (dump if "dumpsys" in args else "" if typed else None)
        s._voice_to_window = lines.append
        with mock.patch.object(sv.syncgroup, "read", lambda: list(members)), \
                mock.patch.object(sv.windowcontrol, "send", lambda iid, line: sent.append((iid, line))):
            s._voice_type(text, enter, sync)
        return adb, lines, sent

    def test_typed_as_keys(self):
        adb, lines, _ = self.typing(enter=True)
        self.assertEqual(adb[1:], [["-s", "palemu-veo:5555", "shell", "input", "text", "ola%sgg"],
                                   ["-s", "palemu-veo:5555", "shell", "input", "keyevent", "66"]])
        self.assertEqual(lines, ["voice say typed " + sv.b64("ola gg")])

    def test_a_failure_is_never_called_typed(self):
        for how in (dict(dump=None), dict(typed=False)):
            with self.subTest(how):
                _, lines, sent = self.typing(sync=True, members=("4", "5"), **how)
                self.assertEqual(len(lines), 1)
                self.assertTrue(lines[0].startswith("voice say error "))
                self.assertEqual(sent, [])

    def test_no_text_box(self):
        adb, lines, _ = self.typing(dump="  mServedInputConnection=null")
        self.assertEqual(len(adb), 1)                       # only the look
        self.assertEqual(lines, ["voice say nobox " + sv.b64("ola gg")])

    def test_what_cant_be_typed(self):
        adb, lines, _ = self.typing(text="你好")
        self.assertEqual(adb, [])
        self.assertTrue(lines[0].startswith("voice say unsupported "))

    def test_followers_type_it_too(self):
        _, _, sent = self.typing(sync=True, members=("2", "4", "5"))
        self.assertEqual(sent, [("2", "type {} 0".format(sv.b64("ola gg"))), ("5", "type {} 0".format(sv.b64("ola gg")))])
        _, _, sent = self.typing(sync=True, members=("2", "5"))
        self.assertEqual(sent, [])                          # not in the group: nobody follows it

    def test_typed_lines_from_the_proxy(self):
        s = type("S", (sv.VoiceMixin,), {})()
        got = []
        s._voice_type = lambda text, enter, sync: got.append((text, enter, sync))
        s.type_line("action type {} 1".format(sv.b64("hi there")))
        s.type_line("action type !!! 1")
        self.typed(s)
        self.assertEqual(got, [("hi there", True, False)])

    def typed(self, s):
        """Wait until all that came so far is typed."""
        done, typing = threading.Event(), s._voice_type
        s._voice_type = lambda text, *job: typing(text, *job) if text else done.set()
        s._voice_queue("", False, False)
        self.assertTrue(done.wait(5))
        s.voice_close()

    def test_one_text_is_typed_after_the_other(self):
        s = type("S", (sv.VoiceMixin,), {})()
        s.voice_cfg, log = {"enter": False, "sync": False}, []

        def typing(text, _enter, _sync):
            log.append("start " + text)
            time.sleep(0.02)
            log.append("end " + text)
            if text == "b":
                raise RuntimeError("adb went away")
        s._voice_type = typing
        with self.assertLogs(sv.log, "ERROR"):
            for text in "abc":
                s.type_line("action type {} 0".format(sv.b64(text)))
            s._voice_heard({"final": "d"})
            deadline = time.monotonic() + 5
            while len(log) < 8 and time.monotonic() < deadline:
                time.sleep(0.01)
        self.assertEqual(log, [w + t for t in "abcd" for w in ("start ", "end ")])
        self.typed(s)


class TypeLineTest(unittest.TestCase):
    def test_only_well_formed_type_lines_from_the_user(self):
        from palemu.session.proxy import server
        p = server.Proxy.__new__(server.Proxy)
        p.conns, emitted = [], []
        p.emit = emitted.append
        self.assertTrue(p._session_line(b"type aGk= 1", True))
        self.assertEqual(emitted, ["action type aGk= 1"])
        self.assertTrue(p._session_line(b"type aGk= 1; rm", True))       # refused, but still not a setting
        self.assertTrue(p._session_line(b"type aGk= 1", False))          # not from the user's socket
        self.assertEqual(emitted, ["action type aGk= 1"])


if __name__ == "__main__":
    unittest.main()
