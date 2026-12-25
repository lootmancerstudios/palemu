# SPDX-License-Identifier: GPL-3.0-or-later
import array
import io
import os
import socket
import struct
import tempfile
import threading
import time
import unittest
from unittest import mock

from palemu.session import wlproto as P
from palemu.session.proxy import (actions, buffers, chrome, clipboard, common, connection, dragdrop, events,
                                  geometry, ids, input, model, pinch, requests, server, session, surfaces,
                                  windowstate, wire)


def _namespace():
    """Everything the proxy's modules define, under one name for the tests."""
    ns = {}
    for m in (common, wire, ids, model, geometry, requests, surfaces, buffers, events, windowstate, input,
              clipboard, dragdrop, chrome, actions, pinch, session, connection, server):
        ns.update({k: v for k, v in vars(m).items() if not k.startswith("__")})
    return type("wp", (), {k: staticmethod(v) if callable(v) and not isinstance(v, type) and
                           type(v).__name__ == "function" else v for k, v in ns.items()})


wp = _namespace()
from palemu.session import wlschema
from palemu.session.wlproto import Reader, msg, parse

# HWC-side object ids used in the scenarios
REG, COMP, SUBC, VPR, WM, SEAT, PTR, KBD, OUT, FRAC_MGR = 2, 3, 4, 5, 6, 7, 8, 9, 20, 21
S, V0, XS, TL, L, LSUB, LV = 10, 11, 12, 13, 14, 15, 16


def fixed(v):
    return P.float_to_fixed(v)


class Harness:
    def __init__(self, zoom="50", frame=False, width=1280, height=720, close_action="stop"):
        self.events = []
        cfg = wp.Config("3", "Game", width, height, zoom, frame, "dark", close_action)
        cfg.resize_edges = True        # as on GNOME, whatever desktop runs the tests
        cfg.centre_by_geometry = True
        self.s = wp.Session(cfg, self.events.append)
        self.c2s = wp.Stream(self.s.on_request, self.s.post_feed_c2s)
        self.s2c = wp.Stream(self.s.on_event)
        self.s.c2s, self.s.s2c = self.c2s, self.s2c

    def req(self, *msgs, fds=()):
        self.c2s.feed(b"".join(msgs), list(fds))
        out = parse(bytes(self.c2s.out))
        self.c2s.out.clear()
        return out

    def ev(self, *msgs):
        self.s2c.feed(b"".join(msgs), [])
        out = parse(bytes(self.s2c.out))
        self.s2c.out.clear()
        return out

    def server_out(self):
        out = parse(bytes(self.c2s.out))
        self.c2s.out.clear()
        return out

    def setup_globals(self, frame_globals=False):
        self.req(msg(1, P.WL_DISPLAY_GET_REGISTRY, "n", REG), msg(1, P.WL_DISPLAY_SYNC, "n", 30))
        globs = [(1, "wl_compositor", 6), (2, "wl_subcompositor", 1), (3, "wp_viewporter", 1),
                 (4, "xdg_wm_base", 7), (5, "wl_seat", 9), (6, "wl_output", 4), (7, "wl_shm", 1),
                 (8, "wp_fractional_scale_manager_v1", 1)]
        if frame_globals:
            globs += [(9, "wp_single_pixel_buffer_manager_v1", 1), (10, "wp_cursor_shape_manager_v1", 2)]
        self.ev(*[msg(REG, P.WL_REGISTRY_EV_GLOBAL, "usu", n, i, v) for n, i, v in globs])
        self.ev(msg(30, P.WL_CALLBACK_EV_DONE, "u", 1), msg(1, P.WL_DISPLAY_EV_DELETE_ID, "u", 30))
        binds = [(1, "wl_compositor", 5, COMP), (2, "wl_subcompositor", 1, SUBC), (3, "wp_viewporter", 1, VPR),
                 (4, "xdg_wm_base", 1, WM), (5, "wl_seat", 5, SEAT), (6, "wl_output", 3, OUT),
                 (8, "wp_fractional_scale_manager_v1", 1, FRAC_MGR)]
        self.req(*[msg(REG, P.WL_REGISTRY_BIND, "usun", n, i, v, new) for n, i, v, new in binds])
        self.req(msg(SEAT, P.WL_SEAT_GET_POINTER, "n", PTR), msg(SEAT, P.WL_SEAT_GET_KEYBOARD, "n", KBD))
        # output: 1366x768 at scale 1
        self.ev(msg(OUT, P.WL_OUTPUT_EV_MODE, "uiii", 1, 1366, 768, 60000))

    def create_window(self, app_id="Waydroid"):
        return self.req(
            msg(COMP, P.WL_COMPOSITOR_CREATE_SURFACE, "n", S),
            msg(VPR, P.WP_VIEWPORTER_GET_VIEWPORT, "no", V0, S),
            msg(WM, P.XDG_WM_BASE_GET_XDG_SURFACE, "no", XS, S),
            msg(XS, P.XDG_SURFACE_GET_TOPLEVEL, "n", TL),
            msg(TL, P.XDG_TOPLEVEL_SET_TITLE, "s", "Waydroid"),
            msg(TL, P.XDG_TOPLEVEL_SET_APP_ID, "s", app_id),
            msg(COMP, P.WL_COMPOSITOR_CREATE_SURFACE, "n", L),
            msg(SUBC, P.WL_SUBCOMPOSITOR_GET_SUBSURFACE, "noo", LSUB, L, S),
            msg(VPR, P.WP_VIEWPORTER_GET_VIEWPORT, "no", LV, L),
        )


def args(payload, sig):
    r = Reader(payload)
    return [getattr(r, k)() for k in sig]


class RegistryStartupTest(unittest.TestCase):
    def test_gpu_globals_precede_outputs_and_hotplug_is_not_delayed(self):
        for dmabuf in (True, False):
            with self.subTest(dmabuf=dmabuf):
                h = Harness()
                h.req(msg(1, P.WL_DISPLAY_GET_REGISTRY, "n", REG), msg(1, P.WL_DISPLAY_SYNC, "n", 30))
                output = msg(REG, P.WL_REGISTRY_EV_GLOBAL, "usu", 1, "wl_output", 3)
                self.assertEqual(h.ev(output), [])
                if dmabuf:
                    gpu = msg(REG, P.WL_REGISTRY_EV_GLOBAL, "usu", 2, "zwp_linux_dmabuf_v1", 3)
                    self.assertEqual(h.ev(gpu), parse(gpu))
                done = msg(30, P.WL_CALLBACK_EV_DONE, "u", 1)
                self.assertEqual(h.ev(done), parse(output + done))
                hotplug = msg(REG, P.WL_REGISTRY_EV_GLOBAL, "usu", 3, "wl_output", 3)
                self.assertEqual(h.ev(hotplug), parse(hotplug))

    def test_initial_output_removal_and_no_outputs(self):
        for outputs in (0, 2):
            with self.subTest(outputs=outputs):
                h = Harness()
                h.req(msg(1, P.WL_DISPLAY_GET_REGISTRY, "n", REG), msg(1, P.WL_DISPLAY_SYNC, "n", 30))
                events = b"".join(msg(REG, P.WL_REGISTRY_EV_GLOBAL, "usu", n, "wl_output", 3)
                                  for n in range(1, outputs + 1))
                if outputs:
                    events += msg(REG, P.WL_REGISTRY_EV_GLOBAL_REMOVE, "u", 1)
                self.assertEqual(h.ev(events), [])
                done = msg(30, P.WL_CALLBACK_EV_DONE, "u", 1)
                self.assertEqual(h.ev(done), parse(events + done))
                self.assertNotIn(1, h.s.globals)


class LabelTest(unittest.TestCase):
    def test_app_window_labels(self):
        h = Harness()
        h.setup_globals()
        out = h.create_window(app_id="waydroid.com.example.game")
        titles = {op: args(p, "s")[0] for o, op, p in out if o == TL}
        self.assertEqual(titles[P.XDG_TOPLEVEL_SET_TITLE], "Palemu · Game")
        self.assertEqual(titles[P.XDG_TOPLEVEL_SET_APP_ID], "palemu.3.com.example.game")
        self.assertIsNone(h.s.window)       # not the full-UI window

    def test_full_ui_labels(self):
        h = Harness()
        h.setup_globals()
        out = h.create_window()
        app = [args(p, "s")[0] for o, op, p in out if o == TL and op == P.XDG_TOPLEVEL_SET_APP_ID]
        self.assertEqual(app, ["palemu.3"])
        self.assertIsNotNone(h.s.window)


class AppWindowConfigureTest(unittest.TestCase):
    def test_unchanged_size_hidden(self):
        # The HWC hotplugs Android's display on every sized configure, and the desktop sends one
        # on each focus change (the activated state, 4): only a new size may reach it
        h = Harness()
        h.setup_globals()
        h.create_window(app_id="waydroid.com.example.game")
        focused = struct.pack("=I", 4)
        sizes = []
        for w, ht, states in ((1280, 720, b""), (1280, 720, focused), (0, 0, b""), (1280, 720, b""),
                              (1000, 600, focused)):
            (_, _, p), = h.ev(msg(TL, P.XDG_TOPLEVEL_EV_CONFIGURE, "iia", w, ht, states))
            sizes.append(args(p, "ii"))
        self.assertEqual(sizes, [[1280, 720], [0, 0], [0, 0], [0, 0], [1000, 600]])


class CalibrationMaximizeTest(unittest.TestCase):
    def test_maximize_before_app_id_is_dropped(self):
        # The HWC maximizes its full-UI toplevel before naming it: left alone, GNOME keeps it
        # maximized (the unmaximize comes once it is known, and is dropped)
        h = Harness()
        h.setup_globals()
        h.req(msg(COMP, P.WL_COMPOSITOR_CREATE_SURFACE, "n", S),
              msg(WM, P.XDG_WM_BASE_GET_XDG_SURFACE, "no", XS, S),
              msg(XS, P.XDG_SURFACE_GET_TOPLEVEL, "n", TL))
        self.assertEqual(h.req(msg(TL, P.XDG_TOPLEVEL_SET_MAXIMIZED)), [])
        h.req(msg(TL, P.XDG_TOPLEVEL_SET_APP_ID, "s", "Waydroid"))
        self.assertEqual(h.req(msg(TL, P.XDG_TOPLEVEL_UNSET_MAXIMIZED)), [])
        self.assertEqual(h.req(msg(TL, P.XDG_TOPLEVEL_SET_MAXIMIZED)), [])     # nor once it is named

    def test_app_windows_may_maximize(self):
        h = Harness()
        h.setup_globals()
        h.create_window(app_id="waydroid.com.example.game")
        (o, op, _), = h.req(msg(TL, P.XDG_TOPLEVEL_SET_MAXIMIZED))
        self.assertEqual((o, op), (TL, P.XDG_TOPLEVEL_SET_MAXIMIZED))


class ZoomTest(unittest.TestCase):
    def setUp(self):
        self.h = Harness(zoom="50")
        self.h.setup_globals()
        self.h.create_window()

    def test_destinations_positions_geometry_scaled(self):
        h = self.h
        out = h.req(msg(V0, P.WP_VIEWPORT_SET_DESTINATION, "ii", 1280, 720),
                    msg(LV, P.WP_VIEWPORT_SET_DESTINATION, "ii", 1280, 720),
                    msg(LSUB, P.WL_SUBSURFACE_SET_POSITION, "ii", 0, 0),
                    msg(XS, P.XDG_SURFACE_SET_WINDOW_GEOMETRY, "iiii", 0, 0, 1280, 720))
        d = {o: args(p, "iiii"[:len(p) // 4]) for o, op, p in out}
        self.assertEqual(d[V0], [640, 360])
        self.assertEqual(d[LV], [640, 360])
        self.assertEqual(d[LSUB], [0, 0])
        self.assertEqual(d[XS], [0, 0, 640, 360])

    def test_damage_becomes_full_and_opaque_region_dropped(self):
        out = self.h.req(msg(L, P.WL_SURFACE_DAMAGE, "iiii", 10, 10, 20, 20),
                         msg(S, P.WL_SURFACE_SET_OPAQUE_REGION, "o", 99))
        self.assertEqual(len(out), 1)
        self.assertEqual(args(out[0][2], "iiii"), [0, 0, wp.FULL_DAMAGE, wp.FULL_DAMAGE])

    def test_pointer_and_touch_unscaled(self):
        h = self.h
        out = h.ev(msg(PTR, P.WL_POINTER_EV_ENTER, "uoff", 5, L, fixed(320.0), fixed(180.5)),
                   msg(PTR, P.WL_POINTER_EV_MOTION, "uff", 1, fixed(10.0), fixed(20.0)))
        enter = args(out[0][2], "uoff")
        self.assertEqual((P.fixed_to_float(enter[2]), P.fixed_to_float(enter[3])), (640.0, 361.0))
        motion = args(out[1][2], "uff")
        self.assertEqual((P.fixed_to_float(motion[1]), P.fixed_to_float(motion[2])), (20.0, 40.0))

    def test_touch_cancel_ends_every_point(self):
        h = self.h
        h.req(msg(SEAT, P.WL_SEAT_GET_TOUCH, "n", 17))
        h.ev(msg(17, P.WL_TOUCH_EV_DOWN, "uuoiff", 5, 1, L, 0, fixed(10.0), fixed(10.0)), msg(17, P.WL_TOUCH_EV_FRAME))
        out = h.ev(msg(17, P.WL_TOUCH_EV_CANCEL))
        self.assertEqual([(o, op) for o, op, _ in out], [(17, P.WL_TOUCH_EV_CANCEL)])    # the HWC had a point
        self.assertEqual(h.s.touches, {})

    def test_destroyed_subsurface_leaves_the_tree(self):
        h = self.h
        h.req(msg(LSUB, P.WL_SUBSURFACE_DESTROY))
        self.assertIsNone(h.s.surfaces[L].parent)
        self.assertFalse(h.s.in_tree(L))
        h.req(msg(SUBC, P.WL_SUBCOMPOSITOR_GET_SUBSURFACE, "noo", 17, L, S))   # no duplicate child
        self.assertEqual(h.s.surfaces[S].children, [L])

    def test_destroyed_input_objects_are_forgotten(self):
        h = self.h
        h.ev(msg(1, P.WL_DISPLAY_EV_DELETE_ID, "u", PTR), msg(1, P.WL_DISPLAY_EV_DELETE_ID, "u", SEAT))
        self.assertEqual((h.s.pointer, h.s.seat, h.s.keyboard), (None, None, KBD))

    def test_configure_hidden_and_resize_rezooms(self):
        h = self.h
        h.req(msg(V0, P.WP_VIEWPORT_SET_DESTINATION, "ii", 1280, 720), msg(S, P.WL_SURFACE_COMMIT))
        states = struct.pack("=I", P.XDG_TOPLEVEL_STATE_RESIZING)
        out = h.ev(msg(TL, P.XDG_TOPLEVEL_EV_CONFIGURE, "iia", 960, 540, states),
                   msg(XS, P.XDG_SURFACE_EV_CONFIGURE, "u", 77))
        cfg = args(out[0][2], "iia")
        self.assertEqual(cfg[:2], [0, 0])          # the HWC never sees a real size
        self.assertAlmostEqual(h.s.zoom, 0.75)
        out = h.req(msg(XS, P.XDG_SURFACE_ACK_CONFIGURE, "u", 77))
        dests = {o: args(p, "ii") for o, op, p in out if o == V0}
        self.assertEqual(dests[V0], [960, 540])
        self.assertIn((S, P.WL_SURFACE_COMMIT), [(o, op) for o, op, _ in out])

    def test_toplevel_without_viewport_gets_ours(self):
        """Android 11's HWC draws on the toplevel's surface and gives it no viewport."""
        h = Harness(zoom="50")
        h.setup_globals()
        h.req(msg(COMP, P.WL_COMPOSITOR_CREATE_SURFACE, "n", S),
              msg(WM, P.XDG_WM_BASE_GET_XDG_SURFACE, "no", XS, S),
              msg(XS, P.XDG_SURFACE_GET_TOPLEVEL, "n", TL),
              msg(TL, P.XDG_TOPLEVEL_SET_APP_ID, "s", "Waydroid"),
              msg(XS, P.XDG_SURFACE_SET_WINDOW_GEOMETRY, "iiii", 0, 0, 1280, 720))
        out = h.req(msg(S, P.WL_SURFACE_COMMIT))
        vp = h.s.window.own_vp
        self.assertIn((h.s.my_globals["wp_viewporter"], P.WP_VIEWPORTER_GET_VIEWPORT), [(o, op) for o, op, _ in out])
        self.assertEqual([args(p, "ii") for o, op, p in out if o == vp], [[640, 360]])
        h.ev(msg(TL, P.XDG_TOPLEVEL_EV_CONFIGURE, "iia", 960, 540, struct.pack("=I", P.XDG_TOPLEVEL_STATE_RESIZING)),
             msg(XS, P.XDG_SURFACE_EV_CONFIGURE, "u", 77))
        out = h.req(msg(XS, P.XDG_SURFACE_ACK_CONFIGURE, "u", 77))
        self.assertEqual([args(p, "ii") for o, op, p in out if o == vp], [[960, 540]])
        # the HWC asking for one after all: ours goes first
        out = h.req(msg(VPR, P.WP_VIEWPORTER_GET_VIEWPORT, "no", V0, S))
        self.assertEqual([(o, op) for o, op, _ in out], [(vp, P.WP_VIEWPORT_DESTROY), (VPR, P.WP_VIEWPORTER_GET_VIEWPORT)])
        self.assertIsNone(h.s.window.own_vp)

    def test_output_scale_normalised(self):
        h = self.h
        out = h.ev(msg(OUT, P.WL_OUTPUT_EV_SCALE, "i", 2))
        self.assertEqual(args(out[0][2], "i"), [1])
        self.assertEqual(h.s.outputs[OUT]["scale"], 2)
        h.req(msg(FRAC_MGR, P.WP_FRACTIONAL_SCALE_MANAGER_GET, "no", 30, S))
        out = h.ev(msg(30, P.WP_FRACTIONAL_SCALE_EV_PREFERRED, "u", 180))
        self.assertEqual(args(out[0][2], "u"), [120])

    def test_auto_zoom_fits_output(self):
        h = Harness(zoom="auto", width=1080, height=1920)
        h.setup_globals()
        h.create_window()
        h.req(msg(V0, P.WP_VIEWPORT_SET_DESTINATION, "ii", 1080, 1920))
        self.assertAlmostEqual(h.s.zoom, (768 - wp.PANEL_ALLOWANCE) / 1920, places=3)


class RotationTest(unittest.TestCase):
    """A portrait instance whose Android turns its display for a landscape app."""

    def setUp(self):
        h = self.h = Harness(zoom="50", width=720, height=1280)
        h.setup_globals()
        h.create_window()
        h.req(msg(V0, P.WP_VIEWPORT_SET_DESTINATION, "ii", 720, 1280),
              msg(LV, P.WP_VIEWPORT_SET_SOURCE, "iiii", 0, 0, fixed(720), fixed(1280)),
              msg(LV, P.WP_VIEWPORT_SET_DESTINATION, "ii", 720, 1280),
              msg(LSUB, P.WL_SUBSURFACE_SET_POSITION, "ii", 0, 0),
              msg(XS, P.XDG_SURFACE_SET_WINDOW_GEOMETRY, "iiii", 0, 0, 720, 1280),
              msg(L, P.WL_SURFACE_COMMIT), msg(S, P.WL_SURFACE_COMMIT))

    def turn(self, rotation):
        self.h.s.cfg.rotation = rotation
        self.h.s.rotated()
        out = self.h.server_out()
        return {(o, op): p for o, op, p in out}, [(o, op) for o, op, _ in out]

    def test_window_turns_and_back(self):
        d, order = self.turn(1)
        self.assertEqual(args(d[XS, P.XDG_SURFACE_SET_WINDOW_GEOMETRY], "iiii"), [0, 0, 640, 360])
        self.assertEqual(args(d[V0, P.WP_VIEWPORT_SET_DESTINATION], "ii"), [640, 360])
        self.assertEqual(args(d[LV, P.WP_VIEWPORT_SET_DESTINATION], "ii"), [640, 360])
        self.assertEqual(args(d[LV, P.WP_VIEWPORT_SET_SOURCE], "iiii"), [0, 0, fixed(1280), fixed(720)])
        self.assertEqual(args(d[L, P.WL_SURFACE_SET_BUFFER_TRANSFORM], "i"), [3])
        self.assertEqual(args(d[LSUB, P.WL_SUBSURFACE_SET_POSITION], "ii"), [0, 0])
        self.assertIn((L, P.WL_SURFACE_COMMIT), order)
        self.assertIn((S, P.WL_SURFACE_COMMIT), order)
        # the HWC's next frame is turned too
        out = self.h.req(msg(L, P.WL_SURFACE_SET_BUFFER_TRANSFORM, "i", 0),
                         msg(LV, P.WP_VIEWPORT_SET_SOURCE, "iiii", 0, 0, fixed(720), fixed(1280)))
        self.assertEqual(args(out[0][2], "i"), [3])
        self.assertEqual(args(out[1][2], "iiii"), [0, 0, fixed(1280), fixed(720)])
        # the app closed: portrait again, at the same zoom
        d, _ = self.turn(0)
        self.assertEqual(args(d[XS, P.XDG_SURFACE_SET_WINDOW_GEOMETRY], "iiii"), [0, 0, 360, 640])
        self.assertEqual(args(d[L, P.WL_SURFACE_SET_BUFFER_TRANSFORM], "i"), [0])
        self.assertEqual(args(d[LV, P.WP_VIEWPORT_SET_SOURCE], "iiii"), [0, 0, fixed(720), fixed(1280)])
        self.assertEqual(self.h.s.zoom, 0.5)

    def test_input_turned_back(self):
        self.turn(1)
        out = self.h.ev(msg(PTR, P.WL_POINTER_EV_ENTER, "uoff", 5, L, fixed(100.0), fixed(50.0)))
        enter = args(out[0][2], "uoff")
        # (200, 100) of the landscape picture is (620, 200) of Android's portrait screen
        self.assertEqual((P.fixed_to_float(enter[2]), P.fixed_to_float(enter[3])), (620.0, 200.0))

    def test_controls_land_where_the_mouse_would(self):
        """Game controls, macros and input sync place touches on the picture as shown: turned, they
        must reach the same touch point the mouse does, and come back to where they were placed."""
        s = self.h.s
        self.turn(1)
        # the mouse at (200, 100) of the landscape picture touches (620, 200) (test_input_turned_back)
        x, y = s.view_to_touch(200 / 1280, 100 / 720)
        self.assertEqual((round(x, 3), round(y, 3)), (620.0, 200.0))
        for fx, fy in ((0.9, 0.2), (0.1, 0.95), (0.5, 0.5)):
            tx, ty = s.view_to_touch(fx, fy)
            self.assertEqual(s._finger_clamp(tx, ty), (tx, ty))         # inside Android's display
            self.assertEqual(tuple(round(v, 6) for v in s.touch_to_view(tx, ty)), (fx, fy))

    def test_android11_pointer_stays_turned(self):
        """Android 11's mouse takes positions in the turned frame; touches are still turned back."""
        self.h.s.cfg.logical_pointer = True
        self.turn(1)
        out = self.h.ev(msg(PTR, P.WL_POINTER_EV_ENTER, "uoff", 5, L, fixed(100.0), fixed(50.0)))
        enter = args(out[0][2], "uoff")
        self.assertEqual((P.fixed_to_float(enter[2]), P.fixed_to_float(enter[3])), (200.0, 100.0))
        self.h.req(msg(SEAT, P.WL_SEAT_GET_TOUCH, "n", 30))
        out = self.h.ev(msg(30, P.WL_TOUCH_EV_DOWN, "uuoiff", 6, 0, L, 0, fixed(100.0), fixed(50.0)))
        down = args(out[0][2], "uuoiff")
        self.assertEqual((P.fixed_to_float(down[4]), P.fixed_to_float(down[5])), (620.0, 200.0))

    def test_subsurface_input_uses_layer_dimensions(self):
        h = self.h
        h.req(msg(LV, P.WP_VIEWPORT_SET_DESTINATION, "ii", 100, 200),
              msg(LSUB, P.WL_SUBSURFACE_SET_POSITION, "ii", 80, 90),
              msg(SEAT, P.WL_SEAT_GET_TOUCH, "n", 30))
        for zoom in (0.5, 1.0):
            h.s.set_zoom(zoom)
            for rotation, expected in enumerate(((20, 30), (70, 20), (80, 170), (30, 180))):
                self.turn(rotation)
                x, y = fixed(20 * zoom), fixed(30 * zoom)
                out = h.ev(msg(PTR, P.WL_POINTER_EV_ENTER, "uoff", 5, L, x, y),
                           msg(PTR, P.WL_POINTER_EV_MOTION, "uff", 1, x, y),
                           msg(30, P.WL_TOUCH_EV_DOWN, "uuoiff", 6, 0, L, 0, x, y),
                           msg(30, P.WL_TOUCH_EV_MOTION, "uiff", 1, 0, x, y))
                for (_, _, payload), sig in zip(out, ("uoff", "uff", "uuoiff", "uiff")):
                    self.assertEqual(tuple(P.fixed_to_float(v) for v in args(payload, sig)[-2:]), expected)
                h.ev(msg(30, P.WL_TOUCH_EV_UP, "uui", 7, 1, 0))

    def test_pointer_image_turned_back(self):
        """Android's pointer reaches the HWC's cursor surface turned with the display."""
        h = self.h
        h.req(msg(COMP, P.WL_COMPOSITOR_CREATE_SURFACE, "n", 50),
              msg(VPR, P.WP_VIEWPORTER_GET_VIEWPORT, "no", 51, 50),
              msg(PTR, P.WL_POINTER_SET_CURSOR, "uoii", 5, 50, 4, 4))
        self.turn(1)
        out = h.req(msg(50, P.WL_SURFACE_SET_BUFFER_TRANSFORM, "i", 1),
                    msg(51, P.WP_VIEWPORT_SET_SOURCE, "iiii", 0, 0, fixed(32), fixed(48)),
                    msg(51, P.WP_VIEWPORT_SET_DESTINATION, "ii", 48, 32))
        self.assertEqual(args(out[0][2], "i"), [0])
        self.assertEqual(args(out[1][2], "iiii"), [0, 0, fixed(48), fixed(32)])
        z = h.s.zoom
        self.assertEqual(args(out[2][2], "ii"), [round(32 * z), round(48 * z)])   # at the picture's scale

    def test_pointer_scaled_with_the_picture(self):
        """At half size the picture shows Android's pointer at half size, hotspot included."""
        h = self.h
        h.s.zoom = 0.5
        out = h.req(msg(COMP, P.WL_COMPOSITOR_CREATE_SURFACE, "n", 50),
                    msg(VPR, P.WP_VIEWPORTER_GET_VIEWPORT, "no", 51, 50),
                    msg(PTR, P.WL_POINTER_SET_CURSOR, "uoii", 5, 50, 10, 6),
                    msg(51, P.WP_VIEWPORT_SET_DESTINATION, "ii", 48, 64))
        cur = [args(p, "uoii") for o, op, p in out if o == PTR]
        self.assertEqual(cur, [[5, 50, 5, 3]])
        self.assertEqual([args(p, "ii") for o, op, p in out if o == 51], [[24, 32]])

    def test_rotate_rect(self):
        # the top band of the portrait screen is the left column of the turned picture
        self.assertEqual(wp.rotate_rect(0, 0, 720, 100, 720, 1280, 3), (0, 0, 100, 720))
        self.assertEqual(wp.rotate_rect(0, 0, 720, 100, 720, 1280, 1), (1180, 0, 100, 720))


class FrameTest(unittest.TestCase):
    def setUp(self):
        self.h = Harness(zoom="50", frame=True)
        self.h.setup_globals(frame_globals=True)
        self.h.create_window()
        self.h.req(msg(V0, P.WP_VIEWPORT_SET_DESTINATION, "ii", 1280, 720),
                   msg(XS, P.XDG_SURFACE_SET_WINDOW_GEOMETRY, "iiii", 0, 0, 1280, 720))
        self.out = self.h.req(msg(S, P.WL_SURFACE_COMMIT))   # first commit maps the window

    def test_frame_created_with_fd_before_pool_users(self):
        h = self.h
        out = self.out
        kinds = set(h.s.mine.values())
        self.assertTrue({"surface_title", "surface_toolbar", "surface_border"} <= kinds)
        ops = [(o, op) for o, op, _ in out]
        shm = h.s.my_globals["wl_shm"]
        pool_msgs = [i for i, (o, op) in enumerate(ops) if o == shm and op == P.WL_SHM_CREATE_POOL]
        self.assertEqual(len(pool_msgs), 2)                       # title + toolbar
        self.assertEqual(len(h.c2s.fds), 2)                       # one memfd per pool, queued in order
        for i in pool_msgs:
            pool = args(out[i][2], "ni")[0]
            users = [j for j, (o, op) in enumerate(ops) if o == pool]
            self.assertTrue(all(j > i for j in users))
        geo = [args(p, "iiii") for o, op, p in out if o == XS and op == P.XDG_SURFACE_SET_WINDOW_GEOMETRY]
        self.assertEqual(geo[-1], [0, 0, 640 + 40, 360 + 32])        # the frame inside the toplevel
        for fd in h.c2s.fds:
            os.close(fd)

    def test_title_drag_moves_window(self):
        h = self.h
        title = h.s.window.frame["title"]
        out = h.ev(msg(PTR, P.WL_POINTER_EV_ENTER, "uoff", 9, title, fixed(100.0), fixed(10.0)),
                   msg(PTR, P.WL_POINTER_EV_FRAME),
                   msg(PTR, P.WL_POINTER_EV_BUTTON, "uuuu", 10, 0, P.BTN_LEFT, 1),
                   msg(PTR, P.WL_POINTER_EV_FRAME))
        self.assertEqual(out, [])                                # nothing about our surfaces reaches the HWC
        moves = [args(p, "ou") for o, op, p in h.server_out() if o == TL and op == P.XDG_TOPLEVEL_MOVE]
        self.assertEqual(moves, [[SEAT, 10]])
        for fd in h.c2s.fds:
            os.close(fd)

    def test_frame_edges_resize(self):
        """The title bar's and toolbar's outer edges grip like the border around the window."""
        h = self.h
        f = h.s.window.frame
        shape_dev = lambda: [args(p, "uu")[1] for o, op, p in h.server_out()
                             if o == h.s.cursor_dev and op == P.WP_CURSOR_SHAPE_DEVICE_SET_SHAPE]
        h.ev(msg(PTR, P.WL_POINTER_EV_ENTER, "uoff", 9, f["title"], fixed(100.0), fixed(1.0)))
        self.assertEqual(shape_dev(), [P.CURSOR_SHAPE["n_resize"]])
        h.ev(msg(PTR, P.WL_POINTER_EV_MOTION, "uff", 1, fixed(100.0), fixed(16.0)))   # into the bar: move
        self.assertEqual(shape_dev(), [P.CURSOR_SHAPE["default"]])
        h.ev(msg(PTR, P.WL_POINTER_EV_MOTION, "uff", 2, fixed(100.0), fixed(2.0)),
             msg(PTR, P.WL_POINTER_EV_BUTTON, "uuuu", 10, 0, P.BTN_LEFT, 1))
        resizes = [args(p, "oou") for o, op, p in h.server_out() if o == TL and op == P.XDG_TOPLEVEL_RESIZE]
        self.assertEqual(resizes, [[SEAT, 10, P.RESIZE_EDGE["top"]]])
        # the toolbar's bottom-right corner, and strips just inside the picture's left and bottom
        tw, th = f["sizes"]["toolbar"]
        self.assertEqual(h.s._hit("toolbar", tw - 1, th - 1), "bottom_right")
        self.assertEqual(f["sizes"]["grip_left"], (wp.fr.GRIP, 360))
        self.assertEqual(f["sizes"]["grip_bottom"], (640, wp.fr.GRIP))
        self.assertEqual(h.s._hit("grip_left", 1, 100), "left")
        self.assertEqual(h.s._hit("grip_left", 1, 355), "bottom_left")
        self.assertEqual(h.s._hit("grip_bottom", 300, 1), "bottom")
        # a maximized window doesn't resize
        h.s.window.fill_size = (1366, 736)
        self.assertEqual(h.s._hit("title", 100, 1), "move")
        for fd in h.c2s.fds:
            os.close(fd)

    def test_tooltips_and_grips_stay_above_late_content_layers(self):
        h = self.h
        f = h.s.window.frame
        # Android 13 creates its content after the first toplevel commit/configure roundtrip.
        for sid, sub in ((40, 41), (42, 43)):
            out = h.req(msg(COMP, P.WL_COMPOSITOR_CREATE_SURFACE, "n", sid),
                        msg(SUBC, P.WL_SUBCOMPOSITOR_GET_SUBSURFACE, "noo", sub, sid, S),
                        msg(S, P.WL_SURFACE_COMMIT))
            overlays = [f[kind + "_sub"] for kind in ("toolbar",) + wp.GRIP_KINDS + ("voice", "overlay")]
            stacking = [(o, args(p, "o")[0]) for o, op, p in out if op == P.WL_SUBSURFACE_PLACE_ABOVE
                        and o in overlays]
            self.assertEqual(stacking, [(subid, sid) for subid in overlays])
            ops = [(o, op) for o, op, _ in out]
            for subid, _ in stacking:
                self.assertLess(ops.index((SUBC, P.WL_SUBCOMPOSITOR_GET_SUBSURFACE)),
                                ops.index((subid, P.WL_SUBSURFACE_PLACE_ABOVE)))
                self.assertLess(ops.index((subid, P.WL_SUBSURFACE_PLACE_ABOVE)),
                                ops.index((S, P.WL_SURFACE_COMMIT)))
        for fd in h.c2s.fds:
            os.close(fd)

    def test_grabbed_edge_decides_axis_despite_initial_rounding(self):
        h = self.h
        f = h.s.window.frame
        resizing = struct.pack("=I", P.XDG_TOPLEVEL_STATE_RESIZING)
        for kind, x, y, axis in (("title", 100, 1, 1), ("grip_bottom", 100, 1, 1),
                                 ("grip_left", 1, 100, 0), ("toolbar", 39, 100, 0)):
            h.s.set_zoom(0.5)
            h.ev(msg(PTR, P.WL_POINTER_EV_ENTER, "uoff", 9, f[kind], fixed(x), fixed(y)),
                 msg(PTR, P.WL_POINTER_EV_BUTTON, "uuuu", 10, 0, P.BTN_LEFT, 1))
            # The first configure rounds the other dimension before the pointer has moved.
            h.ev(msg(TL, P.XDG_TOPLEVEL_EV_CONFIGURE, "iia", 681 if axis == 1 else 680,
                     393 if axis == 0 else 392, resizing))
            for delta in (20, 40, 60):
                width, height = 680 + (delta if axis == 0 else 0), 392 + (delta if axis == 1 else 0)
                h.ev(msg(TL, P.XDG_TOPLEVEL_EV_CONFIGURE, "iia", width, height, resizing))
                self.assertAlmostEqual(h.s.zoom, (width - 40) / 1280 if axis == 0 else (height - 32) / 720)
            h.ev(msg(TL, P.XDG_TOPLEVEL_EV_CONFIGURE, "iia", width, height, b""))
        for fd in h.c2s.fds:
            os.close(fd)

    def test_pulling_one_edge_out_grows_the_window(self):
        h = self.h
        resizing = struct.pack("=I", P.XDG_TOPLEVEL_STATE_RESIZING)
        # Sway keeps the undragged side at its original size throughout a drag. Include the
        # unchanged first configure, reversing direction, and the final non-resizing configure.
        for axis in (0, 1):
            for delta in (0, 20, 40, 60, 40, 0):
                width, height = 680 + (delta if axis == 0 else 0), 392 + (delta if axis == 1 else 0)
                h.ev(msg(TL, P.XDG_TOPLEVEL_EV_CONFIGURE, "iia", width, height, resizing),
                     msg(XS, P.XDG_SURFACE_EV_CONFIGURE, "u", 7))
                h.req(msg(XS, P.XDG_SURFACE_ACK_CONFIGURE, "u", 7))
                expected = (width - 40) / 1280 if axis == 0 else (height - 32) / 720
                self.assertAlmostEqual(h.s.zoom, expected)
            h.ev(msg(TL, P.XDG_TOPLEVEL_EV_CONFIGURE, "iia", width, height, b""))
            self.assertAlmostEqual(h.s.zoom, 0.5)
        # The last configure can also retain the original undragged dimension.
        for states in (resizing, resizing, resizing, b""):
            h.ev(msg(TL, P.XDG_TOPLEVEL_EV_CONFIGURE, "iia", 740, 392, states))
            self.assertAlmostEqual(h.s.zoom, 700 / 1280)
        for fd in h.c2s.fds:
            os.close(fd)

    def test_grip_edge(self):
        title = ("top", "left", "right")
        self.assertEqual(wp.fr.grip_edge(100, 1, 680, 32, title), "top")
        self.assertEqual(wp.fr.grip_edge(1, 10, 680, 32, title), "top_left")    # near the corner
        self.assertEqual(wp.fr.grip_edge(1, 25, 680, 32, title), "left")
        self.assertEqual(wp.fr.grip_edge(100, 31, 680, 32, title), None)        # its bottom is the picture's
        self.assertEqual(wp.fr.grip_edge(678, 2, 680, 32, title), "top_right")

    def test_toolbar_back_sends_key(self):
        h = self.h
        toolbar = h.s.window.frame["toolbar"]
        height = h.s.window.frame["sizes"]["toolbar"][1]
        y0, y1 = [(a, b) for x, a, b in wp.fr.toolbar_layout(height) if x == "back"][0]
        self.assertGreater(y0, height / 2)                       # with Home and Recents at the bottom
        y = (y0 + y1) / 2
        out = h.ev(msg(PTR, P.WL_POINTER_EV_ENTER, "uoff", 9, toolbar, fixed(20.0), fixed(y)),
                   msg(PTR, P.WL_POINTER_EV_BUTTON, "uuuu", 10, 0, P.BTN_LEFT, 1),
                   msg(PTR, P.WL_POINTER_EV_BUTTON, "uuuu", 11, 0, P.BTN_LEFT, 0))
        # only the synthesized key events reach the HWC (none of the pointer events)
        self.assertTrue(all(o == KBD for o, op, p in out))
        keys = [args(p, "uuuu")[2:] for o, op, p in out if o == KBD]
        self.assertEqual(keys, [[158, 1], [158, 0]])
        for fd in h.c2s.fds:
            os.close(fd)

    def test_toolbar_tooltip(self):
        h = self.h
        f = h.s.window.frame
        # the tooltip never takes input: it gets an (empty) input region at creation
        self.assertIn(P.WL_SURFACE_SET_INPUT_REGION, [op for o, op, _ in self.out if o == f["tip"]])
        h.s.set_zoom(1)                                        # all buttons fit, including navigation
        for action, y0, y1 in wp.fr.toolbar_layout(f["sizes"]["toolbar"][1]):
            if action is None:
                continue
            with self.subTest(action=action):
                out = h.ev(msg(PTR, P.WL_POINTER_EV_ENTER, "uoff", 9, f["toolbar"], fixed(20.0),
                               fixed((y0 + y1) / 2)))
                self.assertEqual(out, [])
                h.server_out()
                self.assertFalse(h.s.tick())                    # not before the delay
                self.assertEqual(h.s.tip_due[1], action)
                h.s.tip_due = (0, action)
                self.assertTrue(h.s.tick())
                out = h.server_out()
                w, th = wp.fr.tooltip_size(wp.fr.TOOLTIPS[action])
                pos = [args(p, "ii") for o, op, p in out
                       if o == f["tip_sub"] and op == P.WL_SUBSURFACE_SET_POSITION]
                self.assertEqual(pos, [[-w - 6, (y0 + y1 - th) // 2]])   # left of the button, centred
                self.assertIn((f["toolbar"], P.WL_SURFACE_COMMIT), [(o, op) for o, op, _ in out])
                h.ev(msg(PTR, P.WL_POINTER_EV_LEAVE, "uo", 12, f["toolbar"]))
                attach = [args(p, "oii") for o, op, p in h.server_out()
                          if o == f["tip"] and op == P.WL_SURFACE_ATTACH]
                self.assertEqual(attach, [[0, 0, 0]])            # hidden
                self.assertIsNone(h.s.tip_due)
        for fd in h.c2s.fds:
            os.close(fd)

    def test_leaving_toolbar_cancels_pending_tooltip(self):
        h = self.h
        toolbar = h.s.window.frame["toolbar"]
        h.ev(msg(PTR, P.WL_POINTER_EV_ENTER, "uoff", 9, toolbar, fixed(20), fixed(20)))
        self.assertIsNotNone(h.s.tip_due)
        h.ev(msg(PTR, P.WL_POINTER_EV_LEAVE, "uo", 10, toolbar))
        self.assertIsNone(h.s.tip_due)
        self.assertFalse(h.s.tick())
        for fd in h.c2s.fds:
            os.close(fd)

    def test_scroll_rearms_tooltip_for_button_under_pointer(self):
        h = self.h
        h.s.set_zoom(0.25)
        toolbar = h.s.window.frame["toolbar"]
        h.ev(msg(PTR, P.WL_POINTER_EV_ENTER, "uoff", 9, toolbar, fixed(20), fixed(20)))
        h.s.tip_due = (0, "settings")
        self.assertTrue(h.s.tick())
        h.ev(msg(PTR, P.WL_POINTER_EV_AXIS, "uuf", 10, 0, fixed(40.5)))
        self.assertIsNone(h.s.tip_shown)
        self.assertEqual(h.s.tip_due[1], "restart")
        h.s.tip_due = (0, "restart")
        self.assertTrue(h.s.tick())
        self.assertEqual(h.s.tip_shown, "restart")
        for fd in h.c2s.fds:
            os.close(fd)

    def test_short_toolbar_scrolls(self):
        h = self.h
        h.s.set_zoom(0.25)                                       # a 180 px tall toolbar
        f = h.s.window.frame
        height = f["sizes"]["toolbar"][1]
        y = wp.fr.toolbar_end(height) - 10
        self.assertEqual(wp.fr.hit_toolbar(20, 20, height), "settings")
        self.assertNotEqual(h.s._hit("toolbar", 20, y), "fullscreen")
        h.ev(msg(PTR, P.WL_POINTER_EV_ENTER, "uoff", 9, f["toolbar"], fixed(20.0), fixed(y)),
             *[msg(PTR, P.WL_POINTER_EV_AXIS, "uuf", 10, 0, fixed(15.0))] * 40)
        self.assertEqual(h.s.tb_scroll, wp.fr.toolbar_scroll_max(height))   # down to the last entry
        self.assertEqual(h.s.hover["toolbar"], "fullscreen")
        self.assertEqual(h.s._hit("toolbar", 20, height - 20), "recents")  # the navigation stays put
        h.ev(*[msg(PTR, P.WL_POINTER_EV_AXIS, "uuf", 11, 0, fixed(-15.0))] * 40)
        self.assertEqual(h.s.tb_scroll, 0)
        # a touchpad scrolls by fractions of a pixel: the tooltip still goes up
        h.ev(msg(PTR, P.WL_POINTER_EV_AXIS, "uuf", 12, 0, fixed(3.3)))
        h.s.tip_due = (0, "settings")
        self.assertTrue(h.s.tick())
        for fd in h.c2s.fds:
            os.close(fd)

    def test_toolbar_settings_and_restart_ask_session(self):
        h = self.h
        layout = wp.fr.toolbar_layout(h.s.window.frame["sizes"]["toolbar"][1])
        self.assertEqual(layout[0][0], "settings")               # first, so a short window keeps it
        self.assertEqual(layout[1][0], "restart")
        for action, y0, y1 in layout[:2]:
            with self.subTest(action=action):
                out = h.ev(msg(PTR, P.WL_POINTER_EV_ENTER, "uoff", 9, h.s.window.frame["toolbar"], fixed(20.0),
                               fixed((y0 + y1) / 2)),
                           msg(PTR, P.WL_POINTER_EV_BUTTON, "uuuu", 10, 0, P.BTN_LEFT, 1),
                           msg(PTR, P.WL_POINTER_EV_BUTTON, "uuuu", 11, 0, P.BTN_LEFT, 0))
                self.assertEqual(out, [])
                self.assertEqual(h.events.count("action " + action), 1)
        for fd in h.c2s.fds:
            os.close(fd)

    def test_recents_goes_through_daemon(self):
        h = self.h
        h.s.do_action("recents")
        self.assertIn("action key 580", h.events)
        for fd in h.c2s.fds:
            os.close(fd)

    def test_close_not_forwarded(self):
        h = self.h
        out = h.ev(msg(TL, P.XDG_TOPLEVEL_EV_CLOSE))
        self.assertEqual(out, [])
        self.assertIn("close", h.events)
        for fd in h.c2s.fds:
            os.close(fd)

    def test_my_object_events_swallowed(self):
        h = self.h
        buf = next(i for i, k in h.s.mine.items() if k == "buffer_shm")
        self.assertEqual(h.ev(msg(buf, 0)), [])                  # wl_buffer.release
        self.assertEqual(h.ev(msg(1, P.WL_DISPLAY_EV_DELETE_ID, "u", buf)), [])
        for fd in h.c2s.fds:
            os.close(fd)


class WindowStateTest(unittest.TestCase):
    def setUp(self):
        self.h = Harness(zoom="50", frame=True)
        self.h.setup_globals(frame_globals=True)
        self.h.create_window()
        self.h.req(msg(V0, P.WP_VIEWPORT_SET_DESTINATION, "ii", 1280, 720),
                   msg(LSUB, P.WL_SUBSURFACE_SET_POSITION, "ii", 0, 0))
        self.h.req(msg(S, P.WL_SURFACE_COMMIT))
        self.h.server_out()

    def tearDown(self):
        for fd in self.h.c2s.fds:
            os.close(fd)

    def configure(self, w, h_, *states):
        raw = struct.pack("={}I".format(len(states)), *states)
        self.h.ev(msg(TL, P.XDG_TOPLEVEL_EV_CONFIGURE, "iia", w, h_, raw), msg(XS, P.XDG_SURFACE_EV_CONFIGURE, "u", 5))
        return self.h.req(msg(XS, P.XDG_SURFACE_ACK_CONFIGURE, "u", 5))

    def test_maximized_fills_with_centred_content(self):
        h = self.h
        out = self.configure(1366, 736, P.XDG_TOPLEVEL_STATE_MAXIMIZED)
        geo = [args(p, "iiii") for o, op, p in out if o == XS and op == P.XDG_SURFACE_SET_WINDOW_GEOMETRY]
        self.assertEqual(geo[-1], [0, 0, 1366, 736])                        # exactly the maximized size
        area = (1366 - 40, 736 - 32)
        self.assertAlmostEqual(h.s.zoom, min(area[0] / 1280, area[1] / 720))
        dest = [args(p, "ii") for o, op, p in out if o == V0]
        self.assertEqual(dest[-1], [1366, 736])                             # the toplevel spans the window
        pos = [args(p, "ii") for o, op, p in out if o == LSUB]
        dw, dh = int(round(1280 * h.s.zoom)), int(round(720 * h.s.zoom))
        self.assertEqual(pos[-1], [(area[0] - dw) // 2, 32 + (area[1] - dh) // 2])   # centred, below the title
        # un-maximize restores the previous zoom
        self.configure(0, 0)
        self.assertAlmostEqual(h.s.zoom, 0.5)

    def test_double_click_title_toggles_maximize(self):
        h = self.h
        title = h.s.window.frame["title"]
        h.ev(msg(PTR, P.WL_POINTER_EV_ENTER, "uoff", 9, title, fixed(100.0), fixed(10.0)),
             msg(PTR, P.WL_POINTER_EV_BUTTON, "uuuu", 10, 0, P.BTN_LEFT, 1),
             msg(PTR, P.WL_POINTER_EV_BUTTON, "uuuu", 11, 0, P.BTN_LEFT, 0),
             msg(PTR, P.WL_POINTER_EV_BUTTON, "uuuu", 12, 0, P.BTN_LEFT, 1))
        ops = [op for o, op, p in h.server_out() if o == TL]
        self.assertIn(P.XDG_TOPLEVEL_SET_MAXIMIZED, ops)

    def test_f11_and_esc_control_fullscreen(self):
        h = self.h
        h.ev(msg(KBD, P.WL_KEYBOARD_EV_ENTER, "uoa", 3, S, b""))
        out = h.ev(msg(KBD, P.WL_KEYBOARD_EV_KEY, "uuuu", 4, 0, 87, 1),
                   msg(KBD, P.WL_KEYBOARD_EV_KEY, "uuuu", 5, 0, 87, 0))
        self.assertEqual(out, [])                                           # F11 never reaches Android
        self.assertIn(P.XDG_TOPLEVEL_SET_FULLSCREEN, [op for o, op, p in h.server_out() if o == TL])
        self.configure(1366, 768, P.XDG_TOPLEVEL_STATE_FULLSCREEN)
        h.server_out()
        out = h.ev(msg(KBD, P.WL_KEYBOARD_EV_KEY, "uuuu", 6, 0, 1, 1),
                   msg(KBD, P.WL_KEYBOARD_EV_KEY, "uuuu", 7, 0, 1, 0))
        self.assertEqual(out, [])
        self.assertIn(P.XDG_TOPLEVEL_UNSET_FULLSCREEN, [op for o, op, p in h.server_out() if o == TL])
        # outside fullscreen Esc is a normal key (Android Back)
        self.configure(0, 0)
        out = h.ev(msg(KBD, P.WL_KEYBOARD_EV_KEY, "uuuu", 8, 0, 1, 1))
        self.assertEqual(len(out), 1)

    def test_keyboard_focus_on_frame_goes_to_window(self):
        h = self.h
        title = h.s.window.frame["title"]
        out = h.ev(msg(KBD, P.WL_KEYBOARD_EV_ENTER, "uoa", 3, title, b""))
        self.assertEqual([(o, op, args(p, "uo")) for o, op, p in out],
                         [(KBD, P.WL_KEYBOARD_EV_ENTER, [3, S])])           # never a surface the HWC lacks
        out = h.ev(msg(KBD, 2, "uo", 4, title))
        self.assertEqual([(o, op, args(p, "uo")) for o, op, p in out],
                         [(KBD, 2, [4, S])])

    def test_keyboard_held_without_window(self):
        h = self.h
        title = h.s.window.frame["title"]
        h.s.window = None
        self.assertEqual(h.ev(msg(KBD, P.WL_KEYBOARD_EV_ENTER, "uoa", 3, title, b"")), [])
        self.assertEqual(h.ev(msg(KBD, P.WL_KEYBOARD_EV_KEY, "uuuu", 4, 0, 30, 1)), [])
        self.assertEqual(h.ev(msg(KBD, 2, "uo", 5, title)), [])

    def test_frame_lies_inside_the_toplevel(self):
        """Compositors route input by the toplevel's bounds (Hyprland strictly): the title bar and
        the toolbar are inside them, with the picture below the title bar."""
        h = self.h
        h.server_out()
        h.s.apply_now()
        out = h.server_out()
        f = h.s.window.frame
        dw, dh = h.s.content_size()
        sub_pos = {o: args(p, "ii") for o, op, p in out if op == P.WL_SUBSURFACE_SET_POSITION}
        self.assertEqual(sub_pos[f["title_sub"]], [0, 0])
        self.assertEqual(sub_pos[f["toolbar_sub"]], [dw, 32])
        self.assertEqual(sub_pos[LSUB], [0, 32])
        top = [args(p, "ii") for o, op, p in out if o == V0]
        self.assertEqual(top[-1], [dw + 40, dh + 32])
        geo = [args(p, "iiii") for o, op, p in out if o == XS and op == P.XDG_SURFACE_SET_WINDOW_GEOMETRY]
        self.assertEqual(geo[-1], [0, 0, dw + 40, dh + 32])

    def test_nav_glyphs_render(self):
        from palemu.session import frame
        data, w, h_, stride = frame.render_toolbar(400, 1, "dark")
        self.assertEqual(len(data), stride * h_)
        bg = bytes(data[0:4])                                        # a corner: the background
        for action, y0, y1 in frame.toolbar_layout(400):
            if action in frame.NAV:
                band = bytes(data[y0 * stride:y1 * stride])
                pixels = {band[i:i + 4] for i in range(0, len(band), 4)}
                self.assertTrue(pixels - {bg}, action)               # something is drawn there


class NestedWindowTest(unittest.TestCase):
    """In the session's Weston on X11 (kiosk: always fullscreen), the X11 window manager's title
    bar moves and resizes the window: ours is gone, the toolbar stays, fullscreen goes to X11."""

    def setUp(self):
        self.h = Harness(zoom="50", frame=True)
        self.h.s.cfg.nested = True
        self.h.setup_globals(frame_globals=True)
        self.h.create_window()
        self.h.req(msg(V0, P.WP_VIEWPORT_SET_DESTINATION, "ii", 1280, 720),
                   msg(LSUB, P.WL_SUBSURFACE_SET_POSITION, "ii", 0, 0))
        self.h.req(msg(S, P.WL_SURFACE_COMMIT))
        self.h.server_out()

    def test_kiosk_fullscreen_is_a_window_with_the_toolbar_and_no_title(self):
        h = self.h
        out = self.configure(1290, 703, P.XDG_TOPLEVEL_STATE_FULLSCREEN)
        self.assertTrue(h.s.framed)
        self.assertEqual(h.s.frame_extent(), (40, 0))
        self.assertAlmostEqual(h.s.zoom, min((1290 - 40) / 1280, 703 / 720))
        geo = [args(p, "iiii") for o, op, p in out if o == XS and op == P.XDG_SURFACE_SET_WINDOW_GEOMETRY]
        self.assertEqual(geo[-1], [0, 0, 1290, 703])
        f = h.s.window.frame
        self.assertEqual(f["sizes"]["title"], "hidden")
        self.assertEqual(f["sizes"]["toolbar"][0], 40)

    def test_fullscreen_goes_to_the_session(self):
        h = self.h
        self.configure(1290, 703, P.XDG_TOPLEVEL_STATE_FULLSCREEN)
        h.s.toggle_fullscreen()
        self.assertEqual(h.events[-1], "fullscreen")
        self.assertNotIn(P.XDG_TOPLEVEL_SET_FULLSCREEN, [op for o, op, _ in h.server_out() if o == TL])

    def test_x11_fullscreen_drops_the_toolbar_and_esc_leaves(self):
        h = self.h
        self.configure(1920, 1080, P.XDG_TOPLEVEL_STATE_FULLSCREEN)
        proxy = wp.Proxy("", "", h.s.cfg)
        proxy.conns = [mock.Mock(session=h.s)]
        r, w = os.pipe()
        proxy.watch_control(r)
        os.write(w, b"fullscreen 1\n")
        proxy.on_event(None, None)
        self.assertEqual(h.s.frame_extent(), (0, 0))
        self.assertAlmostEqual(h.s.zoom, 1.5)                   # 1920x1080: all of it
        h.ev(msg(KBD, P.WL_KEYBOARD_EV_ENTER, "uoa", 3, S, b""), msg(KBD, P.WL_KEYBOARD_EV_KEY, "uuuu", 4, 0, 1, 1))
        self.assertEqual(h.events[-1], "fullscreen")            # Esc: the session's toggle
        os.close(w)
        proxy.sel.unregister(r)
        os.close(r)

    tearDown = WindowStateTest.tearDown
    configure = WindowStateTest.configure


class Android11BackdropTest(unittest.TestCase):
    def maximized_android11(self, centre_by_geometry=True):
        """An Android 11 window (the HWC draws on its toplevel) maximized to 1366x736: the
        requests that followed, and its frame."""
        h = Harness(zoom="50", frame=True)
        h.s.cfg.centre_by_geometry = centre_by_geometry
        h.setup_globals(frame_globals=True)
        h.req(msg(COMP, P.WL_COMPOSITOR_CREATE_SURFACE, "n", S),
              msg(WM, P.XDG_WM_BASE_GET_XDG_SURFACE, "no", XS, S),
              msg(XS, P.XDG_SURFACE_GET_TOPLEVEL, "n", TL),
              msg(TL, P.XDG_TOPLEVEL_SET_APP_ID, "s", "Waydroid"),
              msg(XS, P.XDG_SURFACE_SET_WINDOW_GEOMETRY, "iiii", 0, 0, 1280, 720))
        h.req(msg(S, P.WL_SURFACE_COMMIT))
        h.server_out()
        h.ev(msg(TL, P.XDG_TOPLEVEL_EV_CONFIGURE, "iia", 1366, 736, struct.pack("=I", P.XDG_TOPLEVEL_STATE_MAXIMIZED)),
             msg(XS, P.XDG_SURFACE_EV_CONFIGURE, "u", 5))
        return h, h.req(msg(XS, P.XDG_SURFACE_ACK_CONFIGURE, "u", 5)), h.s.window.frame

    def test_on_hyprland_the_picture_stays_top_left_on_black(self):
        """Hyprland puts the surface at the window's top-left whatever the geometry's origin, and
        shows nothing above or left of it: no offset, no title bar, the backdrop over the rest."""
        h, out, f = self.maximized_android11(centre_by_geometry=False)
        geo = [args(p, "iiii") for o, op, p in out if o == XS and op == P.XDG_SURFACE_SET_WINDOW_GEOMETRY]
        self.assertEqual(geo[-1], [0, 0, 1366, 736])
        self.assertEqual([args(p, "ii") for o, op, p in out if o == f["backdrop_vp"]], [[1366 - 40, 736]])
        pos = {o: args(p, "ii") for o, op, p in out if o in (f["backdrop_sub"], f["toolbar_sub"])
               and op == P.WL_SUBSURFACE_SET_POSITION}
        self.assertEqual(pos[f["backdrop_sub"]], [0, 0])
        self.assertEqual(pos[f["toolbar_sub"]], [1366 - 40, 0])
        self.assertEqual(f["sizes"]["title"], chrome.HIDDEN)

    def test_black_behind_the_picture_when_maximized(self):
        """Android 11 draws on the toplevel itself: the rest of a maximized window gets a backdrop."""
        h = Harness(zoom="50", frame=True)
        h.setup_globals(frame_globals=True)
        h.req(msg(COMP, P.WL_COMPOSITOR_CREATE_SURFACE, "n", S),
              msg(WM, P.XDG_WM_BASE_GET_XDG_SURFACE, "no", XS, S),
              msg(XS, P.XDG_SURFACE_GET_TOPLEVEL, "n", TL),
              msg(TL, P.XDG_TOPLEVEL_SET_APP_ID, "s", "Waydroid"),
              msg(XS, P.XDG_SURFACE_SET_WINDOW_GEOMETRY, "iiii", 0, 0, 1280, 720))
        h.req(msg(S, P.WL_SURFACE_COMMIT))
        h.server_out()
        f = h.s.window.frame
        h.ev(msg(TL, P.XDG_TOPLEVEL_EV_CONFIGURE, "iia", 1366, 736, struct.pack("=I", P.XDG_TOPLEVEL_STATE_MAXIMIZED)),
             msg(XS, P.XDG_SURFACE_EV_CONFIGURE, "u", 5))
        out = h.req(msg(XS, P.XDG_SURFACE_ACK_CONFIGURE, "u", 5))
        pixel = h.s.my_globals["wp_single_pixel_buffer_manager_v1"]
        colours = [args(p, "nuuuu")[1:] for o, op, p in out if o == pixel]
        self.assertIn([0, 0, 0, 0xffffffff], colours)
        self.assertEqual([args(p, "ii") for o, op, p in out if o == f["backdrop_vp"]], [[1366 - 40, 736 - 32]])
        # the picture can't move on its surface: the window and frame move around it to centre it
        cx = (1366 - 40 - int(round(1280 * h.s.zoom))) // 2
        self.assertGreater(cx, 0)
        geo = [args(p, "iiii") for o, op, p in out if o == XS and op == P.XDG_SURFACE_SET_WINDOW_GEOMETRY]
        self.assertEqual(geo[-1], [-cx, -32, 1366, 736])
        subs = (f["backdrop_sub"], f["title_sub"])
        pos = {o: args(p, "ii") for o, op, p in out if o in subs and op == P.WL_SUBSURFACE_SET_POSITION}
        self.assertEqual(pos[f["backdrop_sub"]], [-cx, 0])
        self.assertEqual(pos[f["title_sub"]], [-cx, -32])
        # fullscreen: GNOME centres the bare picture on its own black, with no offset or backdrop
        h.ev(msg(TL, P.XDG_TOPLEVEL_EV_CONFIGURE, "iia", 1366, 768, struct.pack("=I", P.XDG_TOPLEVEL_STATE_FULLSCREEN)),
             msg(XS, P.XDG_SURFACE_EV_CONFIGURE, "u", 6))
        out = h.req(msg(XS, P.XDG_SURFACE_ACK_CONFIGURE, "u", 6))
        geo = [args(p, "iiii") for o, op, p in out if o == XS and op == P.XDG_SURFACE_SET_WINDOW_GEOMETRY]
        self.assertEqual(geo[-1], [0, 0, 1366, 768])
        self.assertIn((f["backdrop"], P.WL_SURFACE_ATTACH), [(o, op) for o, op, p in out])
        self.assertEqual([args(p, "oii") for o, op, p in out if o == f["backdrop"] and op == P.WL_SURFACE_ATTACH],
                         [[0, 0, 0]])
        for fd in h.c2s.fds:
            os.close(fd)


class BackdropTest(unittest.TestCase):
    def test_a_new_backdrop_buffer_at_each_size(self):
        """Hyprland keeps the HWC's toplevel at the size it had when its one-pixel buffer was
        attached: a window that opened tiled small and grew showed through beyond that. Our backdrop
        covers the picture's area, with a new buffer each time that area's size changes."""
        h = Harness(zoom="50", frame=True)
        h.setup_globals(frame_globals=True)
        h.create_window()
        h.req(msg(V0, P.WP_VIEWPORT_SET_DESTINATION, "ii", 1280, 720),
              msg(XS, P.XDG_SURFACE_SET_WINDOW_GEOMETRY, "iiii", 0, 0, 1280, 720))
        h.req(msg(S, P.WL_SURFACE_COMMIT))
        h.server_out()
        f = h.s.window.frame
        pixel = h.s.my_globals["wp_single_pixel_buffer_manager_v1"]
        tiled = struct.pack("=IIII", 5, 6, 7, 8)
        for serial, (width, height) in enumerate(((680, 420), (1366, 736)), 5):
            h.ev(msg(TL, P.XDG_TOPLEVEL_EV_CONFIGURE, "iia", width, height, tiled),
                 msg(XS, P.XDG_SURFACE_EV_CONFIGURE, "u", serial))
            out = h.req(msg(XS, P.XDG_SURFACE_ACK_CONFIGURE, "u", serial))
            self.assertIn([0, 0, 0, 0xffffffff], [args(p, "nuuuu")[1:] for o, op, p in out if o == pixel])
            self.assertEqual([args(p, "ii") for o, op, p in out if o == f["backdrop_vp"]], [[width - 40, height - 32]])
            pos = [args(p, "ii") for o, op, p in out if o == f["backdrop_sub"] and op == P.WL_SUBSURFACE_SET_POSITION]
            self.assertEqual(pos[-1], [0, 32])                  # under the title bar, at the picture's area
        for fd in h.c2s.fds:
            os.close(fd)


class MatchDisplayTest(unittest.TestCase):
    """A 0x0 device: Android's display follows its window's monitor, through one sized configure
    per change (the HWC hotplugs on any)."""
    ACTIVE = struct.pack("=I", 4)
    OUT2 = 22

    def window(self, h):
        h.setup_globals()
        h.req(msg(REG, P.WL_REGISTRY_BIND, "usun", 6, "wl_output", 3, self.OUT2))
        h.create_window()
        h.ev(msg(TL, P.XDG_TOPLEVEL_EV_CONFIGURE, "iia", 0, 0, self.ACTIVE), msg(XS, P.XDG_SURFACE_EV_CONFIGURE, "u", 4))
        h.req(msg(XS, P.XDG_SURFACE_ACK_CONFIGURE, "u", 4),
              msg(V0, P.WP_VIEWPORT_SET_DESTINATION, "ii", 1366, 768), msg(S, P.WL_SURFACE_COMMIT))
        return h

    @staticmethod
    def sized(out):
        return [args(p, "iia") for o, op, p in out if o == TL and op == P.XDG_TOPLEVEL_EV_CONFIGURE]

    def settle(self, h):
        """The sized configures follow_display sends once its delay is over."""
        if h.s.follow_due:
            h.s.follow_due = (0, h.s.follow_due[1])
        h.s.tick()
        out = parse(bytes(h.s2c.out))
        h.s2c.out.clear()
        return self.sized(out)

    def mode(self, h, w, ht, output=OUT):
        return h.ev(msg(output, P.WL_OUTPUT_EV_MODE, "uiii", 1, w, ht, 60000), msg(output, P.WL_OUTPUT_EV_DONE))

    def test_follows_the_windows_monitor(self):
        h = self.window(Harness(zoom="auto", width=0, height=0))
        h.ev(msg(S, 0, "o", OUT))
        self.assertEqual(self.settle(h), [])                # enter: Android already has its mode
        zoom = h.s.zoom
        self.assertEqual(self.sized(self.mode(h, 1920, 1080)), [])
        self.assertFalse(h.s.tick())                        # not before the mode has held
        self.assertEqual(self.settle(h), [[1920, 1080, self.ACTIVE]])
        self.assertEqual(h.s.res, (1920, 1080))
        self.assertNotEqual(h.s.zoom, zoom)                 # refit to the new monitor
        self.assertLess(1920 * h.s.zoom, 1920 - 2 * wp.fr.BORDER)
        # a burst of modes ends with one done: one configure
        h.ev(msg(OUT, P.WL_OUTPUT_EV_MODE, "uiii", 0, 1280, 720, 60000),
             msg(OUT, P.WL_OUTPUT_EV_MODE, "uiii", 1, 2560, 1440, 60000), msg(OUT, P.WL_OUTPUT_EV_DONE))
        self.assertEqual(self.settle(h), [[2560, 1440, self.ACTIVE]])
        # modes in quick succession (hotplugs that close crash SurfaceFlinger): one, for the last
        self.mode(h, 1280, 720)
        self.mode(h, 3200, 1800)
        self.assertEqual(self.settle(h), [[3200, 1800, self.ACTIVE]])
        self.mode(h, 1280, 720)                             # back before the delay: none
        self.mode(h, 3200, 1800)
        self.assertEqual(self.settle(h), [])
        self.mode(h, 3840, 2160, self.OUT2)                 # another monitor
        self.assertEqual(self.settle(h), [])
        h.ev(msg(S, 0, "o", self.OUT2))
        self.assertEqual(self.settle(h), [[3840, 2160, self.ACTIVE]])
        self.mode(h, 3840, 2160, self.OUT2)                 # no change
        self.assertEqual(self.settle(h), [])

    def test_fixed_size_and_nested_devices_never_get_a_size(self):
        for h in (Harness(zoom="auto"), Harness(zoom="auto", width=0, height=0)):
            h.s.cfg.nested = h.s.match
            self.window(h)
            out = h.ev(msg(S, 0, "o", OUT)) + self.mode(h, 1920, 1080)
            self.assertIsNone(h.s.follow_due)
            self.assertEqual(self.sized(out) + self.settle(h), [])


class StreamTest(unittest.TestCase):
    def test_fd_injection_waits_for_partial_message(self):
        st = wp.Stream(lambda o, op, p: None)
        st.feed(msg(5, 0, "u", 1)[:6], [])          # partial client message buffered
        st.inject(b"X" * 8, fds=[123])
        self.assertEqual(st.fds, [])                # not queued while a partial message is pending
        st.feed(msg(5, 0, "u", 1)[6:], [])
        self.assertEqual(st.fds, [123])
        self.assertTrue(bytes(st.out).endswith(b"X" * 8))

    def test_injection_during_feed_goes_after_current_messages(self):
        st = None

        def handler(o, op, p):
            st.inject(b"INJECTED")
            return None
        st = wp.Stream(handler)
        data = msg(5, 0, "u", 1) + msg(6, 0, "u", 2)
        st.feed(data, [])
        self.assertTrue(bytes(st.out).startswith(data))


    def test_tracked_fds_follow_their_messages(self):
        st = None

        def handler(o, op, p):
            if o == 5:                                  # drop it, keeping its fd
                taken.append(st.take_fd())
                return []
            return None
        taken = []
        st = wp.Stream(handler, count_fds=lambda o, op: 1)
        r1, w1 = os.pipe()
        r2, w2 = os.pipe()
        st.feed(msg(5, 0, "u", 1) + msg(6, 0, "u", 2), [w1, w2])
        self.assertEqual(taken, [w1])
        self.assertEqual(st.fds, [w2])                  # the forwarded message's fd only
        self.assertEqual([o for o, _, _ in parse(bytes(st.out))], [6])
        st.inject(msg(7, 0, "u", 3), fds=[r2])
        self.assertEqual((st.fds, st.out_fds), ([w2, r2], 2))
        for fd in (r1, w1, r2, w2):
            os.close(fd)


DDM, DD, OFFER = 30, 31, 0xff000001


class ClipboardTest(unittest.TestCase):
    """The HWC's clipboard reads are answered by the proxy, never by a slow owner."""

    def setUp(self):
        self.h = h = Harness(frame=False)
        h.c2s = h.s.c2s = wp.Stream(h.s.on_request, h.s.post_feed_c2s, count_fds=lambda o, op: int(
            h.s.objs.get(o) == "wl_data_offer" and op == P.WL_DATA_OFFER_RECEIVE))
        h.setup_globals()
        h.req(msg(REG, P.WL_REGISTRY_BIND, "usun", 9, "wl_data_device_manager", 3, DDM))
        h.req(msg(DDM, P.WL_DATA_DEVICE_MANAGER_GET_DATA_DEVICE, "no", DD, SEAT))

    def offer_selection(self, offer=OFFER):
        h = self.h
        h.ev(msg(DD, P.WL_DATA_DEVICE_EV_DATA_OFFER, "n", offer),
             msg(offer, P.WL_DATA_OFFER_EV_OFFER, "s", "UTF8_STRING"),
             msg(offer, P.WL_DATA_OFFER_EV_OFFER, "s", "text/plain;charset=utf-8"),
             msg(DD, P.WL_DATA_DEVICE_EV_SELECTION, "o", offer))

    def sent_fd(self):
        """The fd our receive sent to the compositor (as flush() would)."""
        self.h.c2s.out_fds -= 1
        return self.h.c2s.fds.pop(0)

    def hwc_reads(self, offer=OFFER):
        """The HWC's read_selection: returns what it reads, and how long it was blocked."""
        r, w = os.pipe()
        self.assertEqual(self.h.req(msg(offer, P.WL_DATA_OFFER_RECEIVE, "s", "text/plain;charset=utf-8"),
                                    fds=[w]), [])           # answered by us, not forwarded
        t0, data = time.monotonic(), b""
        while True:
            b = os.read(r, 4096)
            if not b:
                break
            data += b
        os.close(r)
        return data, time.monotonic() - t0

    def test_text_fetched_by_us_reaches_the_hwc(self):
        self.offer_selection()
        (o, op, p), = self.h.server_out()                  # we asked the compositor ourselves
        self.assertEqual((o, op, args(p, "s")), (OFFER, P.WL_DATA_OFFER_RECEIVE, ["text/plain;charset=utf-8"]))
        owner = self.sent_fd()                              # the owner writes and closes
        os.write(owner, "olá".encode())
        os.close(owner)
        self.assertEqual(self.hwc_reads()[0], "olá".encode())

    def test_slow_owner_does_not_block_the_hwc(self):
        self.offer_selection()
        self.h.server_out()
        owner = self.sent_fd()                              # never answers
        data, blocked = self.hwc_reads()
        self.assertEqual(data, b"")
        self.assertLess(blocked, wp.CLIP_WAIT + 1)
        self.assertEqual(self.h.s.clip_stats["late"], 1)
        os.close(owner)

    def test_own_selection_answered_without_asking(self):
        h = self.h
        h.req(msg(DDM, P.WL_DATA_DEVICE_MANAGER_CREATE_DATA_SOURCE, "n", 40),
              msg(DD, P.WL_DATA_DEVICE_SET_SELECTION, "ou", 40, 7))
        self.offer_selection()
        self.assertEqual(h.server_out(), [])
        self.assertEqual(self.hwc_reads()[0], b"")

    # -- Android's copies, and the PC's text made Android's own --------------------------------

    def pc_text(self, text: bytes, offer=OFFER):
        """The PC's clipboard offered to the HWC, its owner answering with text; waits for the
        proxy to have read it."""
        self.offer_selection(offer)
        self.h.server_out()
        owner = self.sent_fd()
        os.write(owner, text)
        os.close(owner)
        clip = self.h.s.clips[offer]
        self.assertTrue(clip.done.wait(5))
        deadline = time.monotonic() + 5                     # on_text runs just after done
        while time.monotonic() < deadline and clip.on_text and self.h.s.announced != text:
            time.sleep(0.01)

    def android_copies(self, text: bytes, source=40, serial=7):
        """The HWC sets a selection of its own; returns (what reached the compositor, what the
        HWC was sent) once the proxy has read its text."""
        h, watched = self.h, []
        h.s.watch = lambda fd, done: watched.append((fd, done))
        held = h.req(msg(DDM, P.WL_DATA_DEVICE_MANAGER_CREATE_DATA_SOURCE, "n", source),
                     msg(source, P.WL_DATA_SOURCE_OFFER, "s", "text/plain;charset=utf-8"),
                     msg(DD, P.WL_DATA_DEVICE_SET_SELECTION, "ou", source, serial))
        self.assertNotIn(P.WL_DATA_DEVICE_SET_SELECTION, [op for o, op, _ in parse(bytes(h.c2s.out))
                                                          if o == DD])  # held while its text is read
        (o, op, p), = parse(bytes(h.s2c.out))                 # we ask the HWC's source for its text
        self.assertEqual((o, op, args(p, "s")), (source, P.WL_DATA_SOURCE_EV_SEND, ["text/plain;charset=utf-8"]))
        del h.s2c.out[:]
        hwc = h.s2c.fds.pop()
        os.write(hwc, text)
        os.close(hwc)
        (fd, done), = watched
        data = os.read(fd, 1 << 16)
        os.close(fd)
        h.server_out()
        done(data)
        return h.server_out(), parse(bytes(h.s2c.out)), held

    def test_android_copy_goes_on_once_its_text_is_read(self):
        upstream, to_hwc, _ = self.android_copies(b"from android")
        (o, op, p), = upstream
        self.assertEqual((o, op, args(p, "ou")), (DD, P.WL_DATA_DEVICE_SET_SELECTION, [40, 7]))
        self.assertEqual(to_hwc, [])
        self.assertEqual(self.h.s.own_source, 40)

    def test_android_pastes_its_own_copy(self):
        """The HWC can't answer its own receive (it is the one waiting): we do, with its text."""
        self.android_copies(b"copied in android")
        self.offer_selection()                              # the compositor offers the HWC's own source
        self.assertEqual(self.h.server_out(), [])           # nobody upstream is asked
        self.assertEqual(self.hwc_reads()[0], b"copied in android")

    def test_echo_of_the_pcs_text_stays_in_android(self):
        """Android copying what the PC has (an announced copy): the PC's owner keeps the clipboard."""
        self.pc_text(b"from the pc")
        upstream, to_hwc, _ = self.android_copies(b"from the pc")
        self.assertEqual(upstream, [])
        self.assertEqual([(o, op) for o, op, _ in to_hwc], [(40, P.WL_DATA_SOURCE_EV_CANCELLED)])
        self.assertIsNone(self.h.s.own_source)

    def test_a_copy_destroyed_before_its_text_is_read_goes_nowhere(self):
        h, watched = self.h, []
        h.s.watch = lambda fd, done: watched.append((fd, done))
        h.req(msg(DDM, P.WL_DATA_DEVICE_MANAGER_CREATE_DATA_SOURCE, "n", 40),
              msg(40, P.WL_DATA_SOURCE_OFFER, "s", "text/plain;charset=utf-8"),
              msg(DD, P.WL_DATA_DEVICE_SET_SELECTION, "ou", 40, 7),
              msg(40, P.WL_DATA_SOURCE_DESTROY))
        os.close(h.s2c.fds.pop())
        (fd, done), = watched
        os.close(fd)
        h.server_out()
        done(b"late")
        self.assertEqual(h.server_out(), [])                # a set_selection of a gone source would be fatal
        self.assertIsNone(h.s.copy_due)                     # nor is anything waited for
        self.assertFalse(h.s.tick())

    def test_new_pc_text_is_reported_once(self):
        events = []
        self.h.s.emit = events.append
        self.pc_text(b"one", offer=OFFER)
        self.pc_text(b"one", offer=OFFER + 1)               # the same text offered again (a refocus)
        self.assertEqual(events, ["clipboard"])
        self.pc_text(b"two", offer=OFFER + 2)
        self.assertEqual(events, ["clipboard", "clipboard"])
        self.android_copies(b"three")                       # Android's clipboard differs now
        self.h.ev(msg(40, P.WL_DATA_SOURCE_EV_CANCELLED))   # the PC copies again: Android's copy is replaced
        self.pc_text(b"two", offer=OFFER + 3)
        self.assertEqual(events, ["clipboard"] * 3)

    def test_android_copying_the_pcs_old_text_again_goes_to_the_pc(self):
        """The PC copies X, Android copies Y, then Android copies X: a copy, not an echo."""
        self.pc_text(b"X")
        self.android_copies(b"Y", source=40)
        self.h.s2c.out.clear()
        upstream, to_hwc, _ = self.android_copies(b"X", source=41, serial=8)
        self.assertEqual([(o, op, args(p, "ou")) for o, op, p in upstream],
                         [(DD, P.WL_DATA_DEVICE_SET_SELECTION, [41, 8])])
        self.assertNotIn(P.WL_DATA_SOURCE_EV_CANCELLED, [op for o, op, _ in to_hwc])
        self.assertEqual(self.h.s.own_text, b"X")

    def test_a_replaced_held_copy_is_cancelled(self):
        """A newer copy before the first's text came: the first's source is let go, as the
        compositor would, and its text going nowhere."""
        h, watched = self.h, []
        h.s.watch = lambda fd, done: watched.append((fd, done))
        h.req(msg(DDM, P.WL_DATA_DEVICE_MANAGER_CREATE_DATA_SOURCE, "n", 40),
              msg(40, P.WL_DATA_SOURCE_OFFER, "s", "text/plain;charset=utf-8"),
              msg(DD, P.WL_DATA_DEVICE_SET_SELECTION, "ou", 40, 7))
        del h.s2c.out[:]
        h.req(msg(DDM, P.WL_DATA_DEVICE_MANAGER_CREATE_DATA_SOURCE, "n", 41),
              msg(41, P.WL_DATA_SOURCE_OFFER, "s", "text/plain;charset=utf-8"),
              msg(DD, P.WL_DATA_DEVICE_SET_SELECTION, "ou", 41, 8))
        self.assertEqual([(o, op) for o, op, _ in parse(bytes(h.s2c.out))],
                         [(40, P.WL_DATA_SOURCE_EV_CANCELLED), (41, P.WL_DATA_SOURCE_EV_SEND)])
        for fd in h.s2c.fds:
            os.close(fd)
        (fd1, done1), (fd2, done2) = watched
        os.close(fd1), os.close(fd2)
        h.server_out()
        done1(b"first")
        self.assertEqual(h.server_out(), [])
        done2(b"second")
        self.assertEqual([args(p, "ou") for o, op, p in h.server_out()], [[41, 8]])

    def test_a_copy_whose_text_never_comes_goes_on_without_it(self):
        h, watched = self.h, []
        h.s.watch = lambda fd, done: watched.append((fd, done))
        h.req(msg(DDM, P.WL_DATA_DEVICE_MANAGER_CREATE_DATA_SOURCE, "n", 40),
              msg(40, P.WL_DATA_SOURCE_OFFER, "s", "text/plain;charset=utf-8"),
              msg(DD, P.WL_DATA_DEVICE_SET_SELECTION, "ou", 40, 7))
        os.close(h.s2c.fds.pop())
        h.server_out()
        self.assertFalse(h.s.tick())                        # not yet
        with mock.patch.object(wp.time, "monotonic", return_value=time.monotonic() + clipboard.COPY_WAIT_S + 1):
            self.assertTrue(h.s.tick())
        self.assertEqual([args(p, "ou") for o, op, p in h.server_out()], [[40, 7]])
        (fd, done), = watched
        os.close(fd)
        done(b"too late")                                   # nothing twice
        self.assertEqual(h.server_out(), [])
        self.assertEqual(h.s.own_text, b"")

    def test_a_copy_too_large_to_read_whole_is_kept_as_none(self):
        """The pipe reader stops past CLIP_MAX: what it read is a piece, and no piece is kept."""
        h, watched = self.h, []
        h.s.watch = lambda fd, done: watched.append((fd, done))
        h.req(msg(DDM, P.WL_DATA_DEVICE_MANAGER_CREATE_DATA_SOURCE, "n", 40),
              msg(40, P.WL_DATA_SOURCE_OFFER, "s", "text/plain;charset=utf-8"),
              msg(DD, P.WL_DATA_DEVICE_SET_SELECTION, "ou", 40, 7))
        os.close(h.s2c.fds.pop())
        (fd, done), = watched
        os.close(fd)
        h.server_out()
        done(b"x" * (wp.CLIP_MAX + 2))
        self.assertEqual([args(p, "ou") for o, op, p in h.server_out()], [[40, 7]])   # still the selection
        self.assertEqual(h.s.own_text, b"")

    def test_nothing_reported_when_the_pc_has_no_text(self):
        events = []
        self.h.s.emit = events.append
        self.pc_text(b"")
        self.assertEqual(events, [])


class NestedClipboardTest(unittest.TestCase):
    """In the session's Weston on X11, whose clipboard isn't the desktop's: the HWC gets X11's text
    on each focus, and what Android copies goes to X11."""

    def setUp(self):
        ClipboardTest.setUp(self)
        self.h.s.cfg.nested = True

    hwc_reads = ClipboardTest.hwc_reads

    def test_focus_offers_x11_text(self):
        h = self.h
        with mock.patch.object(clipboard, "X11_PASTE", ("printf", "from x11")):
            h.ev(msg(KBD, P.WL_KEYBOARD_EV_ENTER, "uoa", 5, S, b""))
            (_, create, p), (_, sel, q) = h.server_out()
            src = args(p, "n")[0]
            self.assertEqual((create, sel, args(q, "ou")), (P.WL_DATA_DEVICE_MANAGER_CREATE_DATA_SOURCE,
                                                            P.WL_DATA_DEVICE_SET_SELECTION, [src, 5]))
            # Weston offers our typeless source; the HWC is told it is text
            out = h.ev(msg(DD, P.WL_DATA_DEVICE_EV_DATA_OFFER, "n", OFFER),
                       msg(DD, P.WL_DATA_DEVICE_EV_SELECTION, "o", OFFER))
            self.assertIn((OFFER, P.WL_DATA_OFFER_EV_OFFER), [(o, op) for o, op, _ in out])
            self.assertEqual(self.hwc_reads()[0], b"from x11")
            self.assertEqual(h.server_out(), [])           # Weston was never asked

    def test_android_copy_goes_to_x11(self):
        h, watched = self.h, []
        h.s.watch = lambda fd, done: watched.append((fd, done))
        wp.FOCUSED.add(h.s)                 # copies reach X11 while the window has focus
        self.addCleanup(wp.FOCUSED.clear)
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "x11")
            with mock.patch.object(clipboard, "X11_COPY", ("sh", "-c", "cat > " + path)):
                h.req(msg(DDM, P.WL_DATA_DEVICE_MANAGER_CREATE_DATA_SOURCE, "n", 40),
                      msg(40, P.WL_DATA_SOURCE_OFFER, "s", "text/plain;charset=utf-8"),
                      msg(DD, P.WL_DATA_DEVICE_SET_SELECTION, "ou", 40, 7))
                (o, op, p), = parse(bytes(h.s2c.out))     # we ask the HWC's source for its text
                self.assertEqual((o, op, args(p, "s")), (40, P.WL_DATA_SOURCE_EV_SEND, ["text/plain;charset=utf-8"]))
                hwc = h.s2c.fds.pop()
                os.write(hwc, "olá".encode())
                os.close(hwc)
                (fd, done), = watched
                data = os.read(fd, 100)
                os.close(fd)
                done(data)
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline and not (os.path.exists(path) and os.path.getsize(path)):
                    time.sleep(0.05)
                with open(path, "rb") as f:
                    self.assertEqual(f.read(), "olá".encode())


    def test_androids_copy_offered_back_from_x11_is_not_announced(self):
        """X11 offers Android's own copy back at the next focus: no announcement for it."""
        events, h = [], self.h
        h.s.emit = events.append
        wp.FOCUSED.add(h.s)
        self.addCleanup(wp.FOCUSED.clear)
        with mock.patch.object(clipboard, "_set_x11_clipboard"):
            ClipboardTest.android_copies(self, b"copied in android")
        h.s.own_source = None                               # Weston cancelled it: X11's text now
        with mock.patch.object(clipboard, "X11_PASTE", ("printf", "copied in android")):
            h.ev(msg(DD, P.WL_DATA_DEVICE_EV_DATA_OFFER, "n", OFFER),
                 msg(OFFER, P.WL_DATA_OFFER_EV_OFFER, "s", "text/plain;charset=utf-8"),
                 msg(DD, P.WL_DATA_DEVICE_EV_SELECTION, "o", OFFER))
            clip = h.s.clips[OFFER]
            self.assertTrue(clip.done.wait(5))
        time.sleep(0.1)                                     # on_text runs just after done
        self.assertEqual(events, [])

    def test_unfocused_copy_stays_in_android(self):
        """Its text is read (Android pastes it back from us), but X11's clipboard isn't touched."""
        h = self.h
        wp.FOCUSED.clear()
        with mock.patch.object(clipboard, "_set_x11_clipboard") as x11:
            upstream, _, _ = ClipboardTest.android_copies(self, b"secret")
        x11.assert_not_called()
        self.assertEqual([op for _, op, _ in upstream], [P.WL_DATA_DEVICE_SET_SELECTION])   # to Weston only

    def test_off_shares_nothing(self):
        h = self.h
        h.s.cfg.clipboard = "off"
        out = h.ev(msg(DD, P.WL_DATA_DEVICE_EV_DATA_OFFER, "n", OFFER),
                   msg(DD, P.WL_DATA_DEVICE_EV_SELECTION, "o", OFFER))
        self.assertNotIn(P.WL_DATA_DEVICE_EV_SELECTION, [op for o, op, _ in out if o == DD])


class CpuBufferTest(unittest.TestCase):
    """Android's dmabufs reach the compositor as shm: over the same fd ("shared", software
    rendering), or in memory of our own filled through the GPU they come from."""
    SHM, DMABUF, PARAMS, BUF = 30, 31, 32, 33
    AB24 = 0x34324241

    def setUp(self):
        self.h = h = Harness()
        h.s.cfg.cpu_buffers = "shared"
        h.c2s = h.s.c2s = wp.Stream(h.s.on_request, h.s.post_feed_c2s, count_fds=lambda o, op: int(
            h.s.objs.get(o) == "zwp_linux_buffer_params_v1" and op == P.ZWP_LINUX_BUFFER_PARAMS_ADD))
        h.setup_globals()
        h.req(msg(REG, P.WL_REGISTRY_BIND, "usun", 7, "wl_shm", 1, self.SHM),
              msg(REG, P.WL_REGISTRY_BIND, "usun", 11, "zwp_linux_dmabuf_v1", 3, self.DMABUF))
        h.ev(msg(self.SHM, P.WL_SHM_EV_FORMAT, "u", 0), msg(self.SHM, P.WL_SHM_EV_FORMAT, "u", self.AB24))
        self.fd = os.memfd_create("dmabuf")
        os.ftruncate(self.fd, 64 * 4 * 32)

    def create(self, modifier=0):
        h = self.h
        sent = h.req(msg(self.DMABUF, P.ZWP_LINUX_DMABUF_CREATE_PARAMS, "n", self.PARAMS),
                     msg(self.PARAMS, P.ZWP_LINUX_BUFFER_PARAMS_ADD, "uuuuu", 0, 0, 64 * 4, modifier >> 32,
                         modifier & 0xffffffff), fds=[self.fd])
        sent += h.req(msg(self.PARAMS, P.ZWP_LINUX_BUFFER_PARAMS_CREATE_IMMED, "niiuu", self.BUF, 64, 32,
                          self.AB24, 0))
        fds = h.c2s.fds[:h.c2s.out_fds]
        return [(o, op) for o, op, _ in sent], sent[-2:], fds

    def test_linear_buffer_becomes_shm_on_its_own_fd(self):
        ops, (create, destroy), fds = self.create()
        pool = create[0]
        self.assertEqual(ops[:2], [(self.DMABUF, P.ZWP_LINUX_DMABUF_CREATE_PARAMS),
                                   (self.PARAMS, P.ZWP_LINUX_BUFFER_PARAMS_ADD)])
        self.assertEqual(ops[2], (self.SHM, P.WL_SHM_CREATE_POOL))
        self.assertEqual((create[1], args(create[2], "niiiiu")), (P.WL_SHM_POOL_CREATE_BUFFER,
                                                                  [self.BUF, 0, 64, 32, 256, self.AB24]))
        self.assertEqual(destroy[:2], (pool, P.WL_SHM_POOL_DESTROY))
        self.assertEqual(len(fds), 2)          # the dmabuf for add, a copy of it for create_pool
        self.assertEqual(os.fstat(fds[1]).st_ino, os.fstat(self.fd).st_ino)

    def test_tiled_buffer_stays_a_dmabuf(self):
        ops, _, fds = self.create(modifier=1 << 56 | 4)
        self.assertEqual(ops[-1], (self.PARAMS, P.ZWP_LINUX_BUFFER_PARAMS_CREATE_IMMED))
        self.assertEqual(len(fds), 1)

    def test_gpu_buffer_is_copied_into_our_memory_on_attach(self):
        # Our rows are spaced as Mesa maps the buffer's (one copy per frame), or as the dmabuf's
        # when it can't be mapped
        for mapped, stride in ((320, 320), (0, 256)):
            with self.subTest(mapped=mapped):
                self.setUp()
                h, calls = self.h, []

                class Gpu:
                    def import_buffer(self, *a):
                        calls.append(a[1:])
                        return "bo"

                    def map_stride(self, bo, width, height):
                        return mapped

                    def read(self, bo, width, height, mem, stride):
                        calls.append(("read", bo, width, height, stride))
                        mem[:5] = b"frame"

                    def free(self, bo):
                        calls.append(("free", bo))
                h.s.cfg.gpu = Gpu()
                tiled = 1 << 56 | 4                 # any layout the GPU reads
                ops, (create, _), fds = self.create(modifier=tiled)
                self.assertEqual(calls, [(64, 32, self.AB24, 0, 256, tiled)])
                self.assertEqual(ops[2], (self.SHM, P.WL_SHM_CREATE_POOL))
                self.assertEqual(args(create[2], "niiiiu"),
                                 [self.BUF, 0, 64, 32, stride, self.AB24])
                self.assertEqual(os.fstat(fds[1]).st_size, stride * 32)
                self.assertNotEqual(os.fstat(fds[1]).st_ino, os.fstat(self.fd).st_ino)
                h.req(msg(COMP, P.WL_COMPOSITOR_CREATE_SURFACE, "n", S),
                      msg(S, P.WL_SURFACE_ATTACH, "oii", self.BUF, 0, 0))
                self.assertEqual(calls[-1], ("read", "bo", 64, 32, stride))
                self.assertEqual(os.pread(fds[1], 5, 0), b"frame")
                h.ev(msg(1, P.WL_DISPLAY_EV_DELETE_ID, "u", self.BUF))
                self.assertEqual(calls[-1], ("free", "bo"))

    def test_params_fds_are_closed_with_the_connection(self):
        h = self.h
        h.req(msg(self.DMABUF, P.ZWP_LINUX_DMABUF_CREATE_PARAMS, "n", self.PARAMS),
              msg(self.PARAMS, P.ZWP_LINUX_BUFFER_PARAMS_ADD, "uuuuu", 0, 0, 256, 0, 0), fds=[self.fd])
        (kept,) = [plane[0] for plane in h.s.dmabuf_planes[self.PARAMS]]
        os.fstat(kept)
        h.s.close()
        with self.assertRaises(OSError):
            os.fstat(kept)


class OwnDmabufTest(unittest.TestCase):
    """A compositor without linux-dmabuf (Weston drawing in software, on X11): with cpu_buffers
    the proxy serves the HWC one itself, and only the shm buffers it turns into go upstream."""
    SHM, DMABUF, PARAMS, BUF = 30, 31, 32, 33
    AB24 = 0x34324241

    def harness(self, upstream_dmabuf=False):
        h = Harness()
        h.s.cfg.cpu_buffers = "shared"
        h.s.tr = wp.Translator(wlschema.load())
        h.c2s = h.s.c2s = wp.Stream(h.s.on_request, h.s.post_feed_c2s, count_fds=h.s.tr.request_fds)
        h.req(msg(1, P.WL_DISPLAY_GET_REGISTRY, "n", REG), msg(1, P.WL_DISPLAY_SYNC, "n", 40))
        globs = [(7, "wl_shm", 1)] + ([(11, "zwp_linux_dmabuf_v1", 4)] if upstream_dmabuf else [])
        h.ev(*[msg(REG, P.WL_REGISTRY_EV_GLOBAL, "usu", n, i, v) for n, i, v in globs])
        announced = h.ev(msg(40, P.WL_CALLBACK_EV_DONE, "u", 1))
        return h, announced

    def client_out(self, h):
        out = parse(bytes(h.s2c.out))
        h.s2c.out.clear()
        return out

    def test_announced_only_without_the_compositors(self):
        _, announced = self.harness()
        own = msg(REG, P.WL_REGISTRY_EV_GLOBAL, "usu", wp.OWN_DMABUF_NAME, "zwp_linux_dmabuf_v1", 3)
        self.assertEqual(announced, parse(own + msg(40, P.WL_CALLBACK_EV_DONE, "u", 1)))
        _, announced = self.harness(upstream_dmabuf=True)
        self.assertEqual(announced, parse(msg(40, P.WL_CALLBACK_EV_DONE, "u", 1)))

    def test_served_here_and_buffers_go_up_as_shm(self):
        h, _ = self.harness()
        self.assertEqual(h.req(msg(REG, P.WL_REGISTRY_BIND, "usun", 7, "wl_shm", 1, self.SHM)),
                         parse(msg(REG, P.WL_REGISTRY_BIND, "usun", 7, "wl_shm", 1, self.SHM)))
        h.ev(msg(self.SHM, P.WL_SHM_EV_FORMAT, "u", self.AB24))
        self.assertEqual(h.req(msg(REG, P.WL_REGISTRY_BIND, "usun", wp.OWN_DMABUF_NAME,
                                   "zwp_linux_dmabuf_v1", 3, self.DMABUF)), [])
        events = self.client_out(h)
        self.assertEqual({(o, op) for o, op, _ in events},
                         {(self.DMABUF, P.ZWP_LINUX_DMABUF_EV_FORMAT), (self.DMABUF, P.ZWP_LINUX_DMABUF_EV_MODIFIER)})
        modifiers = [args(p, "uuu") for o, op, p in events if op == P.ZWP_LINUX_DMABUF_EV_MODIFIER]
        self.assertIn([self.AB24, 0, 0], modifiers)

        fd = os.memfd_create("dmabuf")
        os.ftruncate(fd, 64 * 4 * 32)
        sent = h.req(msg(self.DMABUF, P.ZWP_LINUX_DMABUF_CREATE_PARAMS, "n", self.PARAMS),
                     msg(self.PARAMS, P.ZWP_LINUX_BUFFER_PARAMS_ADD, "uuuuu", 0, 0, 256, 0, 0), fds=[fd])
        self.assertEqual(sent, [])
        sent = h.req(msg(self.PARAMS, P.ZWP_LINUX_BUFFER_PARAMS_CREATE_IMMED, "niiuu", self.BUF, 64, 32, self.AB24, 0),
                     msg(self.PARAMS, P.ZWP_LINUX_BUFFER_PARAMS_DESTROY))
        self.assertEqual([(o == self.SHM, op) for o, op, _ in sent][:1], [(True, P.WL_SHM_CREATE_POOL)])
        self.assertEqual(args(sent[1][2], "niiiiu"), [self.BUF, 0, 64, 32, 256, self.AB24])
        self.assertEqual(len(sent), 3)                  # create_pool, create_buffer, pool destroy
        self.assertEqual(self.client_out(h), parse(msg(1, P.WL_DISPLAY_EV_DELETE_ID, "u", self.PARAMS)))
        self.assertNotIn(self.PARAMS, h.s.own_dmabuf)

    def test_an_rgba_reader_makes_argb_buffers_abgr(self):
        h = CpuBufferTest()
        h.setUp()

        class Gpu:
            rgba = True

            def import_buffer(self, *a):
                return "bo"

            def map_stride(self, bo, width, height):
                return width * 4

            def read(self, *a):
                return True

            def free(self, bo):
                pass
        h.h.s.cfg.gpu = Gpu()
        h.AB24 = P.DRM_FORMAT_ARGB8888
        _, (create, _), _ = h.create(modifier=1 << 56 | 4)
        self.assertEqual(args(create[2], "niiiiu")[-1], P.DRM_FORMAT_ABGR8888)


class FileDropTest(unittest.TestCase):
    """Files dropped on the window are the proxy's: the APKs among them are reported for installing."""

    def setUp(self):
        self.h = h = Harness(frame=False)
        h.c2s = h.s.c2s = wp.Stream(h.s.on_request, h.s.post_feed_c2s, count_fds=lambda o, op: int(
            h.s.objs.get(o) == "wl_data_offer" and op == P.WL_DATA_OFFER_RECEIVE))
        h.setup_globals()
        h.create_window()
        h.req(msg(REG, P.WL_REGISTRY_BIND, "usun", 9, "wl_data_device_manager", 3, DDM))
        h.req(msg(DDM, P.WL_DATA_DEVICE_MANAGER_GET_DATA_DEVICE, "no", DD, SEAT))
        self.watched = []
        h.s.watch = lambda fd, done: self.watched.append((fd, done))

    def drag(self, *mimes):
        h = self.h
        h.ev(msg(DD, P.WL_DATA_DEVICE_EV_DATA_OFFER, "n", OFFER),
             *[msg(OFFER, P.WL_DATA_OFFER_EV_OFFER, "s", m) for m in mimes])
        return h.ev(msg(DD, P.WL_DATA_DEVICE_EV_ENTER, "uoffo", 9, S, fixed(10.0), fixed(10.0), OFFER))

    def test_apks_dropped_on_the_window_are_installed(self):
        h = self.h
        self.assertEqual(self.drag("text/uri-list", "text/plain;charset=utf-8"), [])   # the HWC sees nothing
        sent = [(o, op) for o, op, _ in h.server_out()]
        self.assertEqual(sent, [(OFFER, P.WL_DATA_OFFER_ACCEPT), (OFFER, P.WL_DATA_OFFER_SET_ACTIONS)])
        self.assertEqual(h.ev(msg(OFFER, P.WL_DATA_OFFER_EV_ACTION, "u", P.DND_ACTION_COPY),
                              msg(DD, P.WL_DATA_DEVICE_EV_MOTION, "uff", 1, fixed(20.0), fixed(20.0)),
                              msg(DD, P.WL_DATA_DEVICE_EV_DROP),
                              msg(DD, P.WL_DATA_DEVICE_EV_LEAVE)), [])
        (o, op, p), = h.server_out()
        self.assertEqual((o, op, args(p, "s")), (OFFER, P.WL_DATA_OFFER_RECEIVE, [wp.URI_LIST]))
        h.c2s.out_fds -= 1
        os.close(h.c2s.fds.pop(0))                       # (the source's end of the pipe)
        (fd, done), = self.watched
        os.close(fd)
        done(b"file:///home/u/My%20Game.apk\r\nfile:///home/u/photo.png\r\n")
        self.assertEqual(h.events, ["install /home/u/My Game.apk"])
        self.assertEqual([(o, op) for o, op, _ in h.server_out()], [(OFFER, P.WL_DATA_OFFER_FINISH)])

    def test_other_drags_still_reach_the_hwc(self):
        (o, op, p), = self.drag("text/plain;charset=utf-8")
        self.assertEqual((o, op), (DD, P.WL_DATA_DEVICE_EV_ENTER))
        self.assertEqual(self.h.server_out(), [])

    def test_apk_paths(self):
        self.assertEqual(wp.apk_paths(b"# comment\nfile://localhost/a/B.APK\nhttps://x/c.apk\n"
                                      b"file://otherhost/d.apk\nfile:///e%0Af.apk\nfile:///g.apk.txt\n"
                                      b"file:///h/game.xapk\n"),
                         ["/a/B.APK", "/h/game.xapk"])


class TranslatorTest(unittest.TestCase):
    def setUp(self):
        from palemu.session import wlschema
        self.tr = wp.Translator(wlschema.load())

    def req(self, data):
        out = self.tr.request(data)
        return parse(out)[0] if out else None

    def test_contiguous_ids_with_proxy_objects_in_between(self):
        tr = self.tr
        self.req(msg(1, P.WL_DISPLAY_GET_REGISTRY, "n", 2))
        self.req(msg(2, P.WL_REGISTRY_BIND, "usun", 1, "wl_compositor", 4, 3))
        # the proxy creates a surface of its own (high id) ...
        o, op, p = self.req(msg(3, P.WL_COMPOSITOR_CREATE_SURFACE, "n", wp.MY_ID_BASE))
        self.assertEqual(args(p, "n"), [4])
        # ... and the HWC's next object gets the next compositor id, not a clash
        o, op, p = self.req(msg(3, P.WL_COMPOSITOR_CREATE_SURFACE, "n", 4))
        self.assertEqual(args(p, "n"), [5])
        self.assertEqual(tr.c2s[4], 5)
        self.assertEqual(tr.c2s[wp.MY_ID_BASE], 4)

    def test_dropped_request_takes_no_compositor_id(self):
        tr = self.tr
        self.req(msg(1, P.WL_DISPLAY_GET_REGISTRY, "n", 2))
        self.req(msg(2, P.WL_REGISTRY_BIND, "usun", 1, "wl_subcompositor", 1, 3))
        self.req(msg(2, P.WL_REGISTRY_BIND, "usun", 2, "wl_compositor", 4, 4))
        top = tr.top
        # its surface is unknown to the compositor: the request goes, and its new id with it
        self.assertIsNone(self.req(msg(3, P.WL_SUBCOMPOSITOR_GET_SUBSURFACE, "noo", 5, 99, 98)))
        self.assertEqual(tr.top, top)
        self.assertNotIn(5, tr.c2s)
        o, op, p = self.req(msg(4, P.WL_COMPOSITOR_CREATE_SURFACE, "n", 5))
        self.assertEqual(args(p, "n"), [top])

    def test_events_translated_back_and_delete_id_frees(self):
        tr = self.tr
        self.req(msg(1, P.WL_DISPLAY_GET_REGISTRY, "n", 2))
        self.req(msg(2, P.WL_REGISTRY_BIND, "usun", 1, "wl_compositor", 4, 3))
        self.req(msg(3, P.WL_COMPOSITOR_CREATE_SURFACE, "n", wp.MY_ID_BASE))    # server id 4
        self.req(msg(3, P.WL_COMPOSITOR_CREATE_SURFACE, "n", 4))                # server id 5
        cobj, payload = tr.event(5, 0, struct.pack("=I", 0))                     # wl_surface.enter on HWC's surface
        self.assertEqual(cobj, 4)
        cobj, payload = tr.event(1, P.WL_DISPLAY_EV_DELETE_ID, struct.pack("=I", 4))
        self.assertEqual(struct.unpack("=I", payload)[0], wp.MY_ID_BASE)       # ours: maps back to our id
        self.assertEqual(tr.free, [4])
        o, op, p = self.req(msg(3, P.WL_COMPOSITOR_CREATE_SURFACE, "n", 6))
        self.assertEqual(args(p, "n"), [4])                                      # freed id reused

    def test_unknown_globals_hidden(self):
        tr = self.tr
        self.req(msg(1, P.WL_DISPLAY_GET_REGISTRY, "n", 2))
        hidden = tr.event(2, P.WL_REGISTRY_EV_GLOBAL, P._enc("u", 40) + P._enc("s", "gtk_shell1") + P._enc("u", 5))
        self.assertIs(hidden, wp.HIDDEN)
        shown = tr.event(2, P.WL_REGISTRY_EV_GLOBAL, P._enc("u", 41) + P._enc("s", "wl_shm") + P._enc("u", 1))
        self.assertIsNotNone(shown)
        self.assertIs(tr.event(2, P.WL_REGISTRY_EV_GLOBAL_REMOVE, P._enc("u", 40)), wp.HIDDEN)

    def test_server_created_objects_keep_ids(self):
        tr = self.tr
        self.req(msg(1, P.WL_DISPLAY_GET_REGISTRY, "n", 2))
        self.req(msg(2, P.WL_REGISTRY_BIND, "usun", 1, "wl_data_device_manager", 3, 3))
        self.req(msg(2, P.WL_REGISTRY_BIND, "usun", 2, "wl_seat", 5, 4))
        self.req(msg(3, 1, "no", 5, 4))                                         # get_data_device(5, seat 4)
        cobj, payload = tr.event(tr.c2s[5], 0, struct.pack("=I", 0xff000001))   # data_offer(new_id)
        self.assertEqual(struct.unpack("=I", payload)[0], 0xff000001)
        self.assertEqual(tr.iface[0xff000001], "wl_data_offer")


class ProxyIntegrationTest(unittest.TestCase):
    """The real proxy between a fake client and a fake compositor."""

    def test_end_to_end_rewrite_and_fd_passing(self):
        tmp = tempfile.mkdtemp()
        upstream_path = os.path.join(tmp, "compositor")
        listen_path = os.path.join(tmp, "sub", "wayland-0")
        comp = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        comp.bind(upstream_path)
        comp.listen(1)

        class Out:
            def __init__(self):
                self.lines = []

            def write(self, s):
                self.lines.append(s)

            def flush(self):
                pass

        out = Out()
        proxy = wp.Proxy(listen_path, upstream_path, wp.Config("9", "Nine", frame=False), out)
        proxy.bind()
        threading.Thread(target=proxy.run, daemon=True).start()
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        client.connect(listen_path)
        server, _ = comp.accept()
        r, w = os.pipe()
        data = (msg(1, 1, "n", 2) +
                msg(2, 0, "usun", 1, "wl_compositor", 4, 3) +
                msg(2, 0, "usun", 2, "xdg_wm_base", 1, 4) +
                msg(2, 0, "usun", 3, "wl_shm", 1, 5) +
                msg(3, 0, "n", 6) +                       # create_surface
                msg(4, 2, "no", 7, 6) +                   # get_xdg_surface
                msg(7, 1, "n", 8) +                       # get_toplevel
                msg(8, 2, "s", "Waydroid") +              # set_title
                msg(5, 0, "ni", 9, 4096))                 # wl_shm.create_pool(fd)
        client.sendmsg([data], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array.array("i", [r]))])
        got, fds = b"", []
        server.settimeout(5)
        while len(parse(got)) < 9:
            chunk, anc, _, _ = server.recvmsg(65536, socket.CMSG_SPACE(64))
            got += chunk
            for _level, _type, payload in anc:
                fds.extend(array.array("i", payload[:len(payload) - len(payload) % 4]))
        msgs = parse(got)
        self.assertEqual(args(msgs[7][2], "s"), ["Palemu · Nine"])
        self.assertEqual(len(fds), 1)
        os.write(w, b"ok")
        self.assertEqual(os.read(fds[0], 2), b"ok")
        for fd in fds + [r, w]:
            os.close(fd)
        client.close()
        server.close()
        comp.close()

    def test_a_failing_handler_does_not_end_the_proxy(self):
        tmp = tempfile.mkdtemp()
        upstream_path, listen_path = os.path.join(tmp, "compositor"), os.path.join(tmp, "wayland-0")
        comp = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        comp.bind(upstream_path)
        comp.listen(1)
        ticks = []

        def tick(session):
            ticks.append(1)
            if len(ticks) == 1:
                raise RuntimeError("a tooltip bug")
            return False
        proxy = wp.Proxy(listen_path, upstream_path, wp.Config("9", "Nine", frame=False), io.StringIO())
        proxy.bind()
        with mock.patch.object(wp.Session, "tick", tick), mock.patch.object(wp.sys, "stderr", io.StringIO()):
            threading.Thread(target=proxy.run, daemon=True).start()
            client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            client.connect(listen_path)
            server, _ = comp.accept()
            server.settimeout(5)
            client.sendall(msg(1, 1, "n", 2))
            self.assertEqual(parse(server.recv(4096)), [(1, 1, struct.pack("=I", 2))])
            self.assertTrue(ticks)
        for s in (client, server, comp):
            s.close()


class DeadObjectTest(unittest.TestCase):
    """A request naming an object already destroyed is fatal to the whole connection: Hyprland
    releases the proxy's frame buffers twice, and a second destroy ended every session there."""

    def test_translator_drops_requests_on_destroyed_objects(self):
        t = wp.Translator(wlschema.load())
        sid = t._bind_new(5, "wl_buffer")
        destroy = msg(5, P.WL_BUFFER_DESTROY)
        self.assertIsNotNone(t.request(destroy))
        self.assertIsNone(t.request(destroy))                 # the second never reaches the compositor
        t._bind_new(6, "wl_surface")
        self.assertIsNone(t.request(msg(6, P.WL_SURFACE_ATTACH, "oii", 5, 0, 0)))   # nor one naming it
        t.event(1, P.WL_DISPLAY_EV_DELETE_ID, struct.pack("=I", sid))
        t._bind_new(5, "wl_buffer")                           # the id is free again: a new object
        self.assertIsNotNone(t.request(destroy))

    def test_own_buffer_released_twice_is_destroyed_once(self):
        h = Harness()
        buf = h.s.new_id("buffer_shm")
        destroys = []
        h.s.to_server = lambda data, fds=(): destroys.append(data)
        for _ in range(2):                                    # what Hyprland sends
            h.s._own_object_event(buf, 0, b"")
        self.assertEqual(destroys, [msg(buf, P.WL_BUFFER_DESTROY)])

    def test_destructors_come_from_the_protocol(self):
        schema = wlschema.load()
        self.assertIn(P.WL_BUFFER_DESTROY, schema["wl_buffer"].destructors)
        self.assertNotIn(P.WL_SURFACE_ATTACH, schema["wl_surface"].destructors)


class ReconnectBackoffTest(unittest.TestCase):
    def test_repeated_protocol_errors_back_off(self):
        events = []
        p = wp.Proxy("/nonexistent", "/nonexistent", wp.Config("3", "Game"), out=io.StringIO())
        p.emit = events.append
        for _ in range(wp.FAIL_LIMIT - 1):
            p.connection_failed()
        self.assertEqual((events, p.refuse_until), ([], 0.0))
        p.connection_failed()
        self.assertEqual(events, ["error {}".format(int(wp.BACKOFF_START))])
        self.assertGreater(p.refuse_until, time.monotonic())
        self.assertEqual(p.backoff, wp.BACKOFF_START * 2)       # the next one waits longer

    def test_a_long_clean_connection_resets_the_backoff(self):
        p = wp.Proxy("/nonexistent", "/nonexistent", wp.Config("3", "Game"), out=io.StringIO())
        p.backoff = wp.BACKOFF_MAX
        p.connection_closed(wp.FAIL_WINDOW + 1)
        self.assertEqual(p.backoff, wp.BACKOFF_START)


class PinchTest(unittest.TestCase):
    TOUCH = 40

    def setUp(self):
        self.h = Harness(zoom="50")
        self.h.setup_globals()
        self.h.create_window()
        self.h.req(msg(V0, P.WP_VIEWPORT_SET_DESTINATION, "ii", 1280, 720),
                   msg(LSUB, P.WL_SUBSURFACE_SET_POSITION, "ii", 0, 0))
        self.h.req(msg(S, P.WL_SURFACE_COMMIT))
        self.h.server_out()
        self.clock = [100.0]
        p = mock.patch.object(wp.time, "monotonic", lambda: self.clock[0])
        p.start()
        self.addCleanup(p.stop)

    def own_touch(self):
        h = self.h
        out = h.ev(msg(SEAT, 0, "u", 3))                       # pointer + keyboard, no touch
        self.assertEqual(args(out[0][2], "u"), [3 | P.WL_SEAT_CAPABILITY_TOUCH])
        self.assertEqual(h.req(msg(SEAT, P.WL_SEAT_GET_TOUCH, "n", self.TOUCH)), [])   # never upstream

    def run_until_idle(self):
        out = []
        for _ in range(100):
            self.clock[0] += 0.02
            self.h.s.tick()
            out += parse(bytes(self.h.s2c.out))
            self.h.s2c.out.clear()
            if self.h.s.pinch is None:
                break
        return out

    def test_ctrl_wheel_pinches_with_two_fingers(self):
        h = self.h
        self.own_touch()
        h.ev(msg(PTR, P.WL_POINTER_EV_ENTER, "uoff", 5, S, fixed(640.0), fixed(360.0)),
             msg(PTR, P.WL_POINTER_EV_FRAME))
        h.ev(msg(KBD, 4, "uuuuu", 6, wp.MOD_CONTROL, 0, 0, 0))
        out = h.ev(msg(PTR, P.WL_POINTER_EV_AXIS, "uuf", 0, 0, fixed(-15.0)),
                   msg(PTR, P.WL_POINTER_EV_FRAME))
        self.assertNotIn(PTR, [o for o, op, p in out])                       # the wheel never reaches Android
        downs = [args(p, "uuoiff") for o, op, p in out if o == self.TOUCH and op == P.WL_TOUCH_EV_DOWN]
        self.assertEqual([d[3] for d in downs], list(wp.PINCH_IDS))
        self.assertTrue(all(d[2] == S for d in downs))
        start = abs(P.fixed_to_float(downs[1][4]) - P.fixed_to_float(downs[0][4]))
        rest = self.run_until_idle()
        moves = [args(p, "uiff") for o, op, p in rest if op == P.WL_TOUCH_EV_MOTION]
        self.assertGreater(len(moves), 4)                                   # spread over frames
        last = {m[1]: P.fixed_to_float(m[2]) for m in moves}
        self.assertGreater(abs(last[9] - last[8]), start)                   # wheel up spreads: zoom in
        ups = [args(p, "uui")[2] for o, op, p in rest if op == P.WL_TOUCH_EV_UP]
        self.assertEqual(sorted(ups), list(wp.PINCH_IDS))

    def test_plain_wheel_scrolls_android_by_default(self):
        h = self.h
        self.own_touch()
        h.ev(msg(PTR, P.WL_POINTER_EV_ENTER, "uoff", 5, S, fixed(640.0), fixed(360.0)))
        out = h.ev(msg(PTR, P.WL_POINTER_EV_AXIS, "uuf", 0, 0, fixed(15.0)))
        self.assertEqual([o for o, op, p in out], [PTR])
        self.assertIsNone(h.s.pinch)

    def test_toolbar_zoom_out_closes_fingers(self):
        h = self.h
        self.own_touch()
        h.s.do_action("zoom_out")
        out = parse(bytes(h.s2c.out))
        h.s2c.out.clear()
        downs = [args(p, "uuoiff") for o, op, p in out if op == P.WL_TOUCH_EV_DOWN]
        start = P.fixed_to_float(downs[1][4]) - P.fixed_to_float(downs[0][4])
        rest = self.run_until_idle()
        last = {m[1]: P.fixed_to_float(m[2]) for m in (args(p, "uiff") for o, op, p in rest
                                                        if op == P.WL_TOUCH_EV_MOTION)}
        self.assertLess(last[9] - last[8], start)

    def test_touch_offered_with_zoom_and_controls_off(self):
        """The left button is a finger on Android whatever else is on."""
        h = self.h
        h.s.cfg.wheel_zoom = "off"
        h.s.cfg.controls = "off"
        out = h.ev(msg(SEAT, 0, "u", 3))
        self.assertEqual(args(out[0][2], "u"), [3 | P.WL_SEAT_CAPABILITY_TOUCH])

    def test_compositor_touch_is_left_alone(self):
        out = self.h.ev(msg(SEAT, 0, "u", 7))                  # a touchscreen of its own
        self.assertEqual(args(out[0][2], "u"), [7])
        self.assertFalse(self.h.s.fake_touch)


class LeftFingerTest(unittest.TestCase):
    """The left button on Android is a finger: older WebViews select text on a mouse drag."""
    TOUCH = PinchTest.TOUCH
    setUp = PinchTest.setUp
    own_touch = PinchTest.own_touch

    def touches(self, out, op):
        sig = {P.WL_TOUCH_EV_DOWN: "uuoiff", P.WL_TOUCH_EV_MOTION: "uiff", P.WL_TOUCH_EV_UP: "uui"}[op]
        return [args(p, sig) for o, op2, p in out if o == self.TOUCH and op2 == op]

    def press(self, pressed, serial=10):
        return self.h.ev(msg(PTR, P.WL_POINTER_EV_BUTTON, "uuuu", serial, 0, P.BTN_LEFT, 1 if pressed else 0),
                         msg(PTR, P.WL_POINTER_EV_FRAME))

    def test_drag_is_a_swipe(self):
        h = self.h
        self.own_touch()
        h.ev(msg(PTR, P.WL_POINTER_EV_ENTER, "uoff", 5, S, fixed(100.0), fixed(300.0)), msg(PTR, P.WL_POINTER_EV_FRAME))
        out = self.press(True)
        self.assertNotIn(PTR, [o for o, op, p in out])                # Android sees no mouse button
        (down,) = self.touches(out, P.WL_TOUCH_EV_DOWN)
        self.assertEqual(down[2], S)
        self.assertEqual((P.fixed_to_float(down[4]), P.fixed_to_float(down[5])), (200.0, 600.0))   # at 50%
        self.assertEqual([op for o, op, p in out if o == self.TOUCH][-1], P.WL_TOUCH_EV_FRAME)
        out = h.ev(msg(PTR, P.WL_POINTER_EV_MOTION, "uff", 1, fixed(100.0), fixed(200.0)), msg(PTR, P.WL_POINTER_EV_FRAME))
        self.assertNotIn(PTR, [o for o, op, p in out])                # no hover while the finger is down
        (move,) = self.touches(out, P.WL_TOUCH_EV_MOTION)
        self.assertEqual((move[1], P.fixed_to_float(move[3])), (down[3], 400.0))
        out = self.press(False, 11)
        self.assertEqual([m[2] for m in self.touches(out, P.WL_TOUCH_EV_UP)], [down[3]])
        self.assertNotIn(PTR, [o for o, op, p in out])
        self.assertEqual(h.s.fingers, {})
        # with the button up, the pointer is a mouse again (hover)
        out = h.ev(msg(PTR, P.WL_POINTER_EV_MOTION, "uff", 2, fixed(120.0), fixed(200.0)), msg(PTR, P.WL_POINTER_EV_FRAME))
        self.assertEqual([o for o, op, p in out], [PTR, PTR])

    def test_leaving_lifts_the_finger(self):
        h = self.h
        self.own_touch()
        h.ev(msg(PTR, P.WL_POINTER_EV_ENTER, "uoff", 5, S, fixed(100.0), fixed(300.0)))
        self.press(True)
        out = h.ev(msg(PTR, P.WL_POINTER_EV_LEAVE, "uo", 6, S))
        self.assertEqual(len(self.touches(out, P.WL_TOUCH_EV_UP)), 1)
        self.assertEqual(h.s.fingers, {})
        out = self.press(False, 12)                                   # its release, if it comes, is a mouse's
        self.assertEqual(self.touches(out, P.WL_TOUCH_EV_UP), [])

    def test_without_a_touch_device_the_button_is_a_mouse_button(self):
        h = self.h
        h.ev(msg(PTR, P.WL_POINTER_EV_ENTER, "uoff", 5, S, fixed(100.0), fixed(300.0)))
        out = self.press(True)
        self.assertEqual([(o, op) for o, op, p in out], [(PTR, P.WL_POINTER_EV_BUTTON), (PTR, P.WL_POINTER_EV_FRAME)])
        self.assertEqual(h.s.fingers, {})


class PingTest(unittest.TestCase):
    def test_pings_are_answered_by_the_proxy(self):
        h = Harness()
        h.setup_globals()
        h.server_out()
        out = h.ev(msg(WM, 0, "u", 77))
        self.assertEqual(out, [])                                   # the HWC never sees it
        self.assertEqual([(o, op, args(p, "u")) for o, op, p in h.server_out()],
                         [(WM, P.XDG_WM_BASE_PONG, [77])])


class RotateButtonTest(unittest.TestCase):
    def test_rotate_asks_the_session(self):
        h = Harness()
        h.s.do_action("rotate")
        self.assertEqual(h.events[-1], "action rotate")

    def test_new_size_reaches_the_next_connection(self):
        cfg = wp.Config("3", "Game", 720, 1600)
        proxy = wp.Proxy("/nonexistent", "/nonexistent", cfg)
        r, w = os.pipe()
        self.addCleanup(os.close, r)
        proxy.watch_control(r)
        os.write(w, b"size 1600 720\nsize nonsense\n")
        os.close(w)
        proxy.on_event(None, None)
        self.assertEqual((cfg.width, cfg.height), (1600, 720))
        self.assertEqual(wp.Session(cfg, lambda e: None).res, (1600, 720))



class DesktopCursorTest(unittest.TestCase):
    def test_android_pointer_image_becomes_the_desktop_arrow(self):
        h = Harness(zoom="50", frame=True)
        h.setup_globals(frame_globals=True)
        h.create_window()
        h.req(msg(V0, P.WP_VIEWPORT_SET_DESTINATION, "ii", 1280, 720),
              msg(LSUB, P.WL_SUBSURFACE_SET_POSITION, "ii", 0, 0))
        h.req(msg(S, P.WL_SURFACE_COMMIT))                          # the frame (and cursor shapes) appear
        h.server_out()
        out = h.req(msg(COMP, P.WL_COMPOSITOR_CREATE_SURFACE, "n", 50),
                    msg(PTR, P.WL_POINTER_SET_CURSOR, "uoii", 7, 50, 10, 6))
        self.assertNotIn(PTR, [o for o, op, p in out])              # Android's image isn't used
        shapes = [args(p, "uu") for o, op, p in out + h.server_out()
                  if o == h.s.cursor_dev and op == P.WP_CURSOR_SHAPE_DEVICE_SET_SHAPE]
        self.assertEqual(shapes, [[7, P.CURSOR_SHAPE["default"]]])
        hide = h.req(msg(PTR, P.WL_POINTER_SET_CURSOR, "uoii", 8, 0, 0, 0))
        self.assertEqual([o for o, op, p in hide], [PTR])           # hiding still reaches the desktop
        for fd in h.c2s.fds:
            os.close(fd)


class ResizeEdgesTest(unittest.TestCase):
    def test_no_transparent_edges_where_the_compositor_resizes(self):
        """Hyprland: no border or grips (blur would show through them); elsewhere they stay."""
        for edges in (True, False):
            h = Harness(zoom="50", frame=True)
            h.s.cfg.resize_edges = edges
            h.setup_globals(frame_globals=True)
            h.create_window()
            h.req(msg(V0, P.WP_VIEWPORT_SET_DESTINATION, "ii", 1280, 720),
                  msg(LSUB, P.WL_SUBSURFACE_SET_POSITION, "ii", 0, 0))
            h.req(msg(S, P.WL_SURFACE_COMMIT))
            sizes = h.s.window.frame["sizes"]
            shown = [p for p in ("border", "grip_left", "grip_bottom") if sizes.get(p) not in (None, "hidden")]
            self.assertEqual(shown, ["border", "grip_left", "grip_bottom"] if edges else [])
            self.assertNotIn(sizes.get("title"), (None, "hidden"))          # the title bar stays
            for fd in h.c2s.fds:
                os.close(fd)


if __name__ == "__main__":
    unittest.main()
