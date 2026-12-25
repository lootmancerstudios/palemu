# SPDX-License-Identifier: GPL-3.0-or-later
"""The monitor the window is on: its scale for what we draw, its size for the automatic zoom."""
import os
import unittest

from palemu.session import wlproto as P
from palemu.session.wlproto import msg
from tests.unit.test_proxy import OUT, REG, S, V0, XS, Harness, args, wp

OUT2 = 22
ENTER, LEAVE = 0, 1


def mode(output, w, h, scale=1):
    return (msg(output, P.WL_OUTPUT_EV_MODE, "uiii", 1, w, h, 60000), msg(output, P.WL_OUTPUT_EV_SCALE, "i", scale),
            msg(output, P.WL_OUTPUT_EV_DONE))


class DrawnScaleTest(unittest.TestCase):
    def setUp(self):
        self.h = h = Harness(zoom="50", frame=True)
        h.setup_globals(frame_globals=True)
        h.req(msg(REG, P.WL_REGISTRY_BIND, "usun", 6, "wl_output", 3, OUT2))
        h.create_window()
        h.req(msg(V0, P.WP_VIEWPORT_SET_DESTINATION, "ii", 1280, 720),
              msg(XS, P.XDG_SURFACE_SET_WINDOW_GEOMETRY, "iiii", 0, 0, 1280, 720))
        h.req(msg(S, P.WL_SURFACE_COMMIT))
        self.addCleanup(lambda: [os.close(fd) for fd in h.c2s.fds])
        self.f = h.s.window.frame

    def drawn(self, *events):
        """part -> the scales it was drawn at because of events"""
        self.h.server_out()
        self.h.ev(*events)
        parts = {self.f[p]: p for p in ("title", "toolbar", "overlay", "voice", "tip")}
        out = {}
        for o, op, p in self.h.server_out():
            if o in parts and op == P.WL_SURFACE_SET_BUFFER_SCALE:
                out.setdefault(parts[o], []).append(args(p, "i")[0])
        return out

    def test_a_window_that_opens_on_a_sharp_monitor(self):
        self.h.ev(*mode(OUT, 2560, 1440, 2))
        self.assertEqual(self.drawn(msg(S, ENTER, "o", OUT)), {"title": [2], "toolbar": [2]})
        self.assertEqual(self.drawn(msg(S, ENTER, "o", OUT), *mode(OUT, 2560, 1440, 2)), {})     # once

    def test_everything_shown_follows(self):
        s = self.h.s
        s.cfg.sync_members = ["3", "4"]
        s.overlay_changed()                          # "Sync with #4" on the picture
        s._show_tip("settings")
        s.voice_line([b"say", b"quiet"])
        self.h.ev(*mode(OUT, 2560, 1440, 2))
        self.assertEqual(self.drawn(msg(S, ENTER, "o", OUT)),
                         {p: [2] for p in ("title", "toolbar", "overlay", "voice", "tip")})

    def test_nothing_is_drawn_again_at_the_same_scale(self):
        self.assertEqual(self.drawn(msg(S, ENTER, "o", OUT), *mode(OUT, 1920, 1080), msg(S, ENTER, "o", OUT2),
                                    msg(S, LEAVE, "o", OUT), msg(S, LEAVE, "o", OUT2)), {})

    def test_a_scale_changed_in_the_settings(self):
        self.h.ev(msg(S, ENTER, "o", OUT))
        self.assertEqual(self.drawn(*mode(OUT, 2560, 1440, 2)), {"title": [2], "toolbar": [2]})
        self.assertEqual(self.drawn(*mode(OUT2, 2560, 1440, 3)), {})                # another monitor's


class WhichMonitorTest(unittest.TestCase):
    def setUp(self):
        self.h = h = Harness(zoom="auto", width=0, height=0)
        h.setup_globals()
        h.req(msg(REG, P.WL_REGISTRY_BIND, "usun", 6, "wl_output", 3, OUT2))
        h.create_window()
        h.req(msg(V0, P.WP_VIEWPORT_SET_DESTINATION, "ii", 1366, 768),
              msg(XS, P.XDG_SURFACE_SET_WINDOW_GEOMETRY, "iiii", 0, 0, 1366, 768), msg(S, P.WL_SURFACE_COMMIT))
        h.ev(*mode(OUT2, 2560, 1440))

    def on(self, *events):
        self.h.ev(*events)
        return self.h.s.surface_output

    def test_a_window_dragged_across_and_back(self):
        self.assertEqual(self.on(msg(S, ENTER, "o", OUT)), OUT)
        self.assertEqual(self.on(msg(S, ENTER, "o", OUT2)), OUT2)
        self.assertIsNotNone(self.h.s.follow_due)               # Android is to take the new one's size
        self.assertEqual(self.on(msg(S, LEAVE, "o", OUT2)), OUT)
        self.assertIsNone(self.h.s.follow_due)                  # it never moved over: it doesn't
        self.assertEqual(self.on(msg(S, ENTER, "o", OUT2), msg(S, LEAVE, "o", OUT)), OUT2)

    def test_a_hidden_window_stays_with_its_monitor(self):
        self.assertEqual(self.on(msg(S, ENTER, "o", OUT), msg(S, LEAVE, "o", OUT)), OUT)
        self.assertEqual(self.on(msg(S, ENTER, "o", OUT2)), OUT2)

    def test_a_monitor_that_is_unplugged(self):
        self.on(msg(S, ENTER, "o", OUT), msg(S, ENTER, "o", OUT2))
        self.assertEqual(self.on(msg(1, P.WL_DISPLAY_EV_DELETE_ID, "u", OUT2)), OUT)
        self.assertIsNone(self.on(msg(1, P.WL_DISPLAY_EV_DELETE_ID, "u", OUT)))
        self.assertIsNone(self.h.s.output_size())


class MonitorSizeTest(unittest.TestCase):
    """What a monitor's size is, in the units windows are placed in."""

    def monitor(self, *events, logical=None, with_xdg_output=True):
        h = Harness(zoom="auto", width=1920, height=1080)
        h.setup_globals()
        if with_xdg_output:
            h.ev(msg(REG, P.WL_REGISTRY_EV_GLOBAL, "usu", 11, "zxdg_output_manager_v1", 3))
        out = h.req(msg(REG, P.WL_REGISTRY_BIND, "usun", 6, "wl_output", 3, OUT2))
        h.ev(msg(1, P.WL_DISPLAY_EV_DELETE_ID, "u", OUT))       # the only monitor
        asked = [args(p, "no") for o, op, p in out if o == h.s.my_globals.get("zxdg_output_manager_v1")]
        self.assertEqual(len(asked), int(with_xdg_output))
        if asked:
            (xdg, output), = asked
            self.assertEqual(output, OUT2)
            events += (msg(xdg, 0, "ii", 0, 0), msg(xdg, 1, "ii", *logical), msg(xdg, 2))
        h.ev(*events)
        self.h = h
        return h.s.output_size()

    @staticmethod
    def turned(transform):
        return msg(OUT2, P.WL_OUTPUT_EV_GEOMETRY, "iiiiissi", 0, 0, 600, 340, 0, "Maker", "Model", transform)

    def test_a_fractional_scale(self):
        self.assertEqual(self.monitor(*mode(OUT2, 1920, 1080, 2), logical=(1536, 864)), (1536, 864))
        self.h.create_window()                       # and the window opens as large as that allows
        self.assertAlmostEqual(self.h.s.zoom, (864 - wp.PANEL_ALLOWANCE) / 1080, places=3)

    def test_plain_monitors(self):
        self.assertEqual(self.monitor(*mode(OUT2, 1920, 1080), logical=(1920, 1080)), (1920, 1080))
        self.assertEqual(self.monitor(*mode(OUT2, 3840, 2160, 2), logical=(1920, 1080)), (1920, 1080))

    def test_a_desktop_that_gives_the_mode_as_its_size(self):
        """GNOME without fractional scaling places monitors in their own pixels."""
        self.assertEqual(self.monitor(*mode(OUT2, 3840, 2160, 2), logical=(3840, 2160)), (1920, 1080))
        self.assertEqual(self.monitor(self.turned(1), *mode(OUT2, 3840, 2160, 2), logical=(2160, 3840)), (1080, 1920))

    def test_a_monitor_on_its_side(self):
        self.assertEqual(self.monitor(self.turned(1), *mode(OUT2, 2560, 1440), logical=(1440, 2560)), (1440, 2560))

    def test_a_compositor_that_doesn_t_say(self):
        for transform, size in ((0, (1280, 720)), (1, (720, 1280)), (2, (1280, 720)), (7, (720, 1280))):
            with self.subTest(transform=transform):
                self.assertEqual(self.monitor(self.turned(transform), *mode(OUT2, 2560, 1440, 2),
                                              with_xdg_output=False), size)

    def test_what_we_asked_with_goes_with_the_monitor(self):
        self.monitor(*mode(OUT2, 1920, 1080), logical=(1920, 1080))
        xdg = self.h.s.outputs[OUT2]["xdg"]
        self.h.ev(msg(1, P.WL_DISPLAY_EV_DELETE_ID, "u", OUT2))
        self.assertIn((xdg, 0), [(o, op) for o, op, _ in self.h.server_out()])


if __name__ == "__main__":
    unittest.main()
