# SPDX-License-Identifier: GPL-3.0-or-later
import os
import tempfile
import unittest
from unittest import mock

from palemu import schema
from palemu.daemon import cpus
from palemu.session import wlproto as P
from palemu.session.wlproto import msg
from tests.unit.test_proxy import LSUB, S, V0, Harness, wp

GB = 1024 ** 3


class PresetTest(unittest.TestCase):
    def sized(self, cores, ram_gb):
        return mock.patch.multiple(schema, host_memory_bytes=lambda: ram_gb * GB), \
            mock.patch.object(schema.os, "cpu_count", lambda: cores)

    def test_presets_fit_the_pc(self):
        a, b = self.sized(16, 32)
        with a, b:
            self.assertEqual(schema.preset_values("low"), {"cpus": "2", "memory": "3G"})
            self.assertEqual(schema.preset_values("balanced"), {"cpus": "4", "memory": "6G"})
            self.assertEqual(schema.preset_values("high"), {"cpus": "8", "memory": "8G"})
            self.assertEqual(schema.preset_values("custom"), {})
            self.assertEqual(schema.preset_of("4", "6G"), "balanced")
            self.assertEqual(schema.preset_of("4", "4G"), "custom")
        a, b = self.sized(4, 6)
        with a, b:
            self.assertEqual(schema.preset_values("high"), {"cpus": "4", "memory": "3G"})
            self.assertEqual(schema.preset_values("low"), {"cpus": "2", "memory": "2G"})
        a, b = self.sized(8, 8)         # an 8 GB PC: Balanced is a new device's 4 GB
        with a, b:
            self.assertEqual(schema.preset_values("balanced"), {"cpus": "4", "memory": "4G"})
            self.assertEqual(schema.preset_values("high"), {"cpus": "8", "memory": "4G"})

    def test_the_daemon_expands_a_preset_and_spots_custom_limits(self):
        from palemu.daemon import main
        cur = mock.Mock(get=lambda k: {"cpus": "4", "memory": "6G"}[k])
        a, b = self.sized(16, 32)
        with a, b:
            self.assertEqual(main._with_preset({"performance": "low"}, cur),
                             {"performance": "low", "cpus": "2", "memory": "3G"})
            self.assertEqual(main._with_preset({"cpus": "3"}, cur)["performance"], "custom")
            self.assertEqual(main._with_preset({"memory": "6G"}, cur)["performance"], "balanced")
            self.assertEqual(main._with_preset({"zoom": "50"}, cur), {"zoom": "50"})


class BackgroundShareTest(unittest.TestCase):
    def test_background_and_back(self):
        with tempfile.TemporaryDirectory() as root:
            d = cpus.cgroup_dir("3", root)
            os.makedirs(d)
            def read(name):
                with open(os.path.join(d, name)) as f:
                    return f.read()
            cpus.set_background("3", "4", True, root)
            self.assertEqual((read("cpu.weight"), read("cpu.max")), ("20", "200000 100000"))
            cpus.set_background("3", "4", False, root)
            self.assertEqual((read("cpu.weight"), read("cpu.max")), ("100", "400000 100000"))
            cpus.set_background("3", "1", True, root)
            self.assertEqual(read("cpu.max"), "100000 100000")        # one core at least
            cpus.set_background("3", "0.5", True, root)
            self.assertEqual(read("cpu.max"), "50000 100000")         # never more than its own limit
            cpus.set_background("3", "", False, root)
            self.assertEqual(read("cpu.max"), "max 100000")


class FpsCounterTest(unittest.TestCase):
    def setUp(self):
        self.h = Harness(zoom="50")
        self.h.setup_globals()
        self.h.create_window()
        self.h.req(msg(V0, P.WP_VIEWPORT_SET_DESTINATION, "ii", 1280, 720),
                   msg(LSUB, P.WL_SUBSURFACE_SET_POSITION, "ii", 0, 0))
        self.h.req(msg(S, P.WL_SURFACE_COMMIT))
        self.clock = [100.0]
        p = mock.patch.object(wp.time, "monotonic", lambda: self.clock[0])
        p.start()
        self.addCleanup(p.stop)
        self.h.s.fps_since = 100.0

    def frames(self, n, seconds, buffer=50):
        for _ in range(n):
            self.clock[0] += seconds / n
            self.h.req(msg(S, P.WL_SURFACE_ATTACH, "oii", buffer, 0, 0), msg(S, P.WL_SURFACE_COMMIT))

    def test_counts_frames_with_a_new_buffer(self):
        h = self.h
        h.s.cfg.fps_counter = True
        self.frames(30, 1.0)
        self.frames(1, 0.05)
        self.assertEqual(h.s.fps_shown, 30)
        self.assertEqual(h.s.fps_status(), "30 fps")
        before = h.s.fps_count
        h.req(msg(S, P.WL_SURFACE_COMMIT))                      # no new buffer: not a frame
        self.assertEqual(h.s.fps_count, before)
        self.clock[0] += 1.5                                    # a still picture counts down
        h.s.tick()
        self.assertLessEqual(h.s.fps_shown, 1)
        h.s.cfg.fps_counter = False
        self.assertIsNone(h.s.fps_status())
        self.assertIsNone(h.s.fps_due())

    def test_fps_line_switches_it(self):
        proxy = wp.Proxy("", "", self.h.s.cfg)
        proxy.conns = [mock.Mock(session=self.h.s)]
        proxy.control_lines([b"fps 1"], user=False)
        self.assertTrue(self.h.s.cfg.fps_counter)
        proxy.control_lines([b"fps 0"], user=True)
        self.assertFalse(self.h.s.cfg.fps_counter)


class EcoDecisionTest(unittest.TestCase):
    def session(self, eco="on", members=()):
        from palemu.session.eco import EcoMixin
        from palemu.session.window import WindowMixin
        s = type("S", (WindowMixin, EcoMixin), {"sound_apply": lambda self: False})()
        s.iid, s.focused, s.calls = "3", True, []
        s._async = lambda method, iid, flag: s.calls.append((method, bool(flag)))
        s.eco_init()
        inst = mock.Mock(get=lambda k: eco)
        self.patches = [mock.patch("palemu.session.eco.Instance.load", lambda iid: inst),
                        mock.patch("palemu.session.eco.syncgroup.read", lambda: list(members)),
                        mock.patch("palemu.session.window.GLib.timeout_add", lambda ms, cb: (cb(), 7)[1]),
                        mock.patch("palemu.session.window.GLib.source_remove", lambda t: None)]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)
        return s

    def test_background_after_focus_goes_and_back(self):
        s = self.session()
        s.window_focus(False)
        self.assertEqual(s.calls, [("SetBackground", True)])
        s.window_focus(True)
        self.assertEqual(s.calls[-1], ("SetBackground", False))

    def test_macros_sync_and_the_setting_keep_full_speed(self):
        s = self.session()
        s.eco_macro(True)
        s.window_focus(False)
        self.assertEqual(s.calls, [])                          # a macro plays: full speed
        s.eco_macro(False)
        self.assertEqual(s.calls, [("SetBackground", True)])
        synced = self.session(members=("3", "4"))
        synced.window_focus(False)
        self.assertEqual(synced.calls, [])                     # in an input-sync group: full speed
        off = self.session(eco="off")
        off.window_focus(False)
        self.assertEqual(off.calls, [])


if __name__ == "__main__":
    unittest.main()
