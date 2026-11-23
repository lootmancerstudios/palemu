# SPDX-License-Identifier: GPL-3.0-or-later
import os
import time
from .. import frame as fr
from .. import wlproto as P
from ..wlproto import msg
from .common import FULL_DAMAGE, GRIP_KINDS, PANEL_ALLOWANCE


class ChromeMixin:
    """The window's frame: title bar, toolbar, tooltips, and what its buttons do."""

    def _my_event(self, obj, op, payload):
        kind = self.mine.get(obj)
        if kind in ("buffer_shm", "buffer_pixel") and op == 0:     # wl_buffer.release
            # Once: Hyprland can release a buffer twice, and a second destroy (before the
            # compositor's delete_id) names a dead object, which ends the connection
            self.mine[obj] = kind + " (destroyed)"
            self.to_server(msg(obj, P.WL_BUFFER_DESTROY))


    # -- frame ------------------------------------------------------------------------------
    def _global(self, interface):
        best = None
        for name, (gi, ver) in self.globals.items():
            if gi == interface:
                best = (name, ver)
        return best

    def _can_frame(self):
        return bool(self.registries) and all(self._global(i) for i in
                                             ("wl_compositor", "wl_subcompositor", "wl_shm", "wp_viewporter"))

    def _bind(self, interface, version):
        if interface in self.my_globals:
            return self.my_globals[interface]
        g = self._global(interface)
        if not g:
            return None
        reg = next(iter(self.registries))
        oid = self.new_id(interface)
        self.to_server(msg(reg, P.WL_REGISTRY_BIND, "usun", g[0], interface, min(version, g[1]), oid))
        self.my_globals[interface] = oid
        return oid

    def _create_frame(self):
        w = self.window
        comp = self._bind("wl_compositor", 4)
        subc = self._bind("wl_subcompositor", 1)
        self._bind("wl_shm", 1)
        vp = self._bind("wp_viewporter", 1)
        self._bind("wp_single_pixel_buffer_manager_v1", 1)
        self._bind("wp_cursor_shape_manager_v1", 1)
        f = {}
        for kind in ("title", "toolbar", "border"):
            sid = self.new_id("surface_" + kind)
            self.to_server(msg(comp, P.WL_COMPOSITOR_CREATE_SURFACE, "n", sid))
            sub = self.new_id("subsurface")
            self.to_server(msg(subc, P.WL_SUBCOMPOSITOR_GET_SUBSURFACE, "noo", sub, sid, w.surface))
            f[kind], f[kind + "_sub"] = sid, sub
        self.to_server(msg(f["title_sub"], P.WL_SUBSURFACE_SET_DESYNC))
        self.to_server(msg(f["toolbar_sub"], P.WL_SUBSURFACE_SET_DESYNC))
        self.to_server(msg(f["border_sub"], P.WL_SUBSURFACE_PLACE_BELOW, "o", w.surface))
        self.to_server(msg(f["border_sub"], P.WL_SUBSURFACE_SET_DESYNC))
        f["border_vp"] = self.new_id("viewport")
        self.to_server(msg(vp, P.WP_VIEWPORTER_GET_VIEWPORT, "no", f["border_vp"], f["border"]))
        # Android 11 draws on the toplevel itself, which has nothing behind its picture: black there
        # when the window is bigger than the picture (maximized, fullscreen; a turned picture)
        f["backdrop"], f["backdrop_sub"] = self.new_id("surface_backdrop"), self.new_id("subsurface")
        self.to_server(msg(comp, P.WL_COMPOSITOR_CREATE_SURFACE, "n", f["backdrop"]))
        self.to_server(msg(subc, P.WL_SUBCOMPOSITOR_GET_SUBSURFACE, "noo", f["backdrop_sub"], f["backdrop"],
                           w.surface))
        self.to_server(msg(f["backdrop_sub"], P.WL_SUBSURFACE_PLACE_BELOW, "o", w.surface))
        self.to_server(msg(f["backdrop_sub"], P.WL_SUBSURFACE_SET_DESYNC))
        f["backdrop_vp"] = self.new_id("viewport")
        self.to_server(msg(vp, P.WP_VIEWPORTER_GET_VIEWPORT, "no", f["backdrop_vp"], f["backdrop"]))
        # Resize grips just inside the picture's left and bottom edges (the title bar and toolbar
        # grip the others), above it: invisible strips, like the border
        for kind in GRIP_KINDS:
            f[kind], f[kind + "_sub"] = self.new_id("surface_" + kind), self.new_id("subsurface")
            self.to_server(msg(comp, P.WL_COMPOSITOR_CREATE_SURFACE, "n", f[kind]))
            self.to_server(msg(subc, P.WL_SUBCOMPOSITOR_GET_SUBSURFACE, "noo", f[kind + "_sub"], f[kind], w.surface))
            self.to_server(msg(f[kind + "_sub"], P.WL_SUBSURFACE_SET_DESYNC))
            f[kind + "_vp"] = self.new_id("viewport")
            self.to_server(msg(vp, P.WP_VIEWPORTER_GET_VIEWPORT, "no", f[kind + "_vp"], f[kind]))
        # Tooltip: a child of the toolbar (whose commits we control: subsurface positions are
        # parent state), left of it over the picture, with an empty input region so clicks
        # and hover go through to whatever is below
        f["tip"], f["tip_sub"] = self.new_id("surface_tip"), self.new_id("subsurface")
        self.to_server(msg(comp, P.WL_COMPOSITOR_CREATE_SURFACE, "n", f["tip"]))
        self.to_server(msg(subc, P.WL_SUBCOMPOSITOR_GET_SUBSURFACE, "noo", f["tip_sub"], f["tip"], f["toolbar"]))
        self.to_server(msg(f["tip_sub"], P.WL_SUBSURFACE_SET_DESYNC))
        region = self.new_id("region")
        self.to_server(msg(comp, P.WL_COMPOSITOR_CREATE_REGION, "n", region))
        self.to_server(msg(f["tip"], P.WL_SURFACE_SET_INPUT_REGION, "o", region))
        self.to_server(msg(region, P.WL_REGION_DESTROY))
        f["sizes"] = {}
        w.frame = f
        self.surface_kinds = {f[k]: k for k in ("title", "toolbar", "border") + GRIP_KINDS}

    def _frame_messages(self):
        """Positions of our subsurfaces (parent state) and fresh buffers when sizes changed."""
        w = self.window
        if not w or not w.frame:
            return []
        f = w.frame
        out = []
        dw, dh = self.content_size()
        ox, oy = self.area_origin()
        backdrop = self.fill_area() if w.own_vp and not w.fullscreen else None
        if f["sizes"].get("backdrop") != backdrop:
            f["sizes"]["backdrop"] = backdrop
            out.extend(self._backdrop_messages(backdrop))
        out.append(msg(f["backdrop_sub"], P.WL_SUBSURFACE_SET_POSITION, "ii", ox, oy))
        hidden = self.fullscreen or not self.cfg.frame
        b, t, m = fr.TOOLBAR_W, self.title_h, fr.BORDER
        if self.cfg.nested and f["sizes"].get("title") != "hidden":
            out.append(msg(f["title"], P.WL_SURFACE_ATTACH, "oii", 0, 0, 0))
            out.append(msg(f["title"], P.WL_SURFACE_COMMIT))
            f["sizes"]["title"] = "hidden"
        if hidden:
            self._tip(None)
            for kind in ("title", "toolbar", "border") + GRIP_KINDS:
                if f["sizes"].get(kind) != "hidden":
                    out.append(msg(f[kind], P.WL_SURFACE_ATTACH, "oii", 0, 0, 0))
                    out.append(msg(f[kind], P.WL_SURFACE_COMMIT))
                    f["sizes"][kind] = "hidden"
            return out
        dw, dh = self.fill_area() or (dw, dh)     # maximized/tiled: frame hugs the window, content centred
        if not self.cfg.nested:
            out.append(msg(f["title_sub"], P.WL_SUBSURFACE_SET_POSITION, "ii", ox, oy - t))
        out.append(msg(f["toolbar_sub"], P.WL_SUBSURFACE_SET_POSITION, "ii", ox + dw, oy))
        out.append(msg(f["border_sub"], P.WL_SUBSURFACE_SET_POSITION, "ii", ox - m, oy - t - m))
        if not self.cfg.nested and f["sizes"].get("title") != (dw + b, t):
            f["sizes"]["title"] = (dw + b, t)
            self._draw("title")
        if f["sizes"].get("toolbar") != (b, dh):
            f["sizes"]["toolbar"] = (b, dh)
            self._draw("toolbar")
        if f["sizes"].get("border") != (dw + b + 2 * m, dh + t + 2 * m):
            f["sizes"]["border"] = (dw + b + 2 * m, dh + t + 2 * m)
            out.extend(self._clear_messages("border", *f["sizes"]["border"]))
        g = fr.GRIP
        for kind, pos, size in (("grip_left", (ox, oy), (g, dh)), ("grip_bottom", (ox, oy + dh - g), (dw, g))):
            if w.fill_size:                  # maximized/tiled: nothing to grip
                size = "hidden"
            else:
                out.append(msg(f[kind + "_sub"], P.WL_SUBSURFACE_SET_POSITION, "ii", *pos))
            if f["sizes"].get(kind) != size:
                f["sizes"][kind] = size
                out.extend(self._clear_messages(kind, *size) if size != "hidden" else
                           [msg(f[kind], P.WL_SURFACE_ATTACH, "oii", 0, 0, 0), msg(f[kind], P.WL_SURFACE_COMMIT)])
        return out

    def _out_scale(self):
        out = self.outputs.get(self.surface_output) or {}
        return max(1, out.get("scale", 1))

    def _draw(self, kind):
        """Render a frame part into a fresh shm buffer; returns messages (fd queued separately)."""
        w = self.window
        f = w.frame
        size = f["sizes"].get(kind)
        if not size or size == "hidden":
            return []
        scale = self._out_scale()
        hover = self.hover.get(kind)
        pressed = self.pressed[1] if self.pressed and self.pressed[0] == kind else None
        if kind == "title":
            data, pw, ph, stride = fr.render_title(size[0], scale, fr.title_text(self.cfg.name, self.cfg.id),
                                                   self.cfg.theme, hover, pressed)
        else:
            self.tb_scroll = min(self.tb_scroll, fr.toolbar_scroll_max(size[1]))
            data, pw, ph, stride = fr.render_toolbar(size[1], scale, self.cfg.theme, hover, pressed,
                                                     fullscreen=w.fullscreen, scroll=self.tb_scroll)
        self._attach(f[kind], data, pw, ph, stride, scale)
        return []

    def _attach(self, sid, data, pw, ph, stride, scale):
        """Show pixels on one of our surfaces, through a fresh shm buffer."""
        shm = self.my_globals.get("wl_shm")
        fd = os.memfd_create("palemu-frame", os.MFD_CLOEXEC)
        os.write(fd, data)
        pool = self.new_id("pool")
        buf = self.new_id("buffer_shm")
        # Everything goes through the injection queue, in order, so the pool's fd
        # always reaches the compositor no later than create_pool itself
        self.to_server(msg(shm, P.WL_SHM_CREATE_POOL, "ni", pool, len(data)), fds=[fd])
        for m in (msg(pool, P.WL_SHM_POOL_CREATE_BUFFER, "niiiiu", buf, 0, pw, ph, stride, P.WL_SHM_FORMAT_ARGB8888),
                  msg(pool, P.WL_SHM_POOL_DESTROY),
                  msg(sid, P.WL_SURFACE_SET_BUFFER_SCALE, "i", scale),
                  msg(sid, P.WL_SURFACE_ATTACH, "oii", buf, 0, 0),
                  msg(sid, P.WL_SURFACE_DAMAGE, "iiii", 0, 0, FULL_DAMAGE, FULL_DAMAGE),
                  msg(sid, P.WL_SURFACE_COMMIT)):
            self.to_server(m)

    # -- toolbar tooltips ---------------------------------------------------------------
    TIP_DELAY = 0.5

    def _tip(self, action):
        """Hovered toolbar button changed: tooltip after a short delay, or at once when one is
        already up (moving along the toolbar), like GTK."""
        if action == self.tip_shown and self.tip_due is None:
            return
        showing = self.tip_shown
        if showing:
            self._hide_tip()
        self.tip_due = None
        if action in fr.TOOLTIPS:
            if showing:
                self._show_tip(action)
            else:
                self.tip_due = (time.monotonic() + self.TIP_DELAY, action)

    def tick(self):
        """From the main loop: follow the monitor or show a tooltip, once their delay has passed.
        True if messages were queued."""
        now, queued = time.monotonic(), False
        if self.follow_due and now >= self.follow_due[0]:
            self.follow_due = None
            queued = self._apply_monitor_mode()
        if self.tip_due and now >= self.tip_due[0]:
            action, self.tip_due = self.tip_due[1], None
            queued = self._show_tip(action) or queued
        if self.gesture_due and now >= self.gesture_due[0]:
            self.gesture_due = None
            queued = self._pinch_step(now) or queued
        return queued

    def _show_tip(self, action):
        f = self.window.frame if self.window else None
        size = f and f["sizes"].get("toolbar")
        span = [(y0, y1) for a, y0, y1 in fr.toolbar_layout(size[1], self.tb_scroll)
                if a == action] if size and size != "hidden" else []
        if not span:
            return False
        text = fr.TOOLTIPS[action]
        w, h = fr.tooltip_size(text)
        scale = self._out_scale()
        y = int((sum(span[0]) - h) // 2)          # wheel scrolling leaves the toolbar at fractions of a pixel
        self.to_server(msg(f["tip_sub"], P.WL_SUBSURFACE_SET_POSITION, "ii", -w - 6, y))
        self.to_server(msg(f["toolbar"], P.WL_SURFACE_COMMIT))     # applies the position
        self._attach(f["tip"], *fr.render_tooltip(text, scale), scale)
        self.tip_shown = action
        return True

    def _hide_tip(self):
        f = self.window.frame if self.window else None
        if f:
            self.to_server(msg(f["tip"], P.WL_SURFACE_ATTACH, "oii", 0, 0, 0))
            self.to_server(msg(f["tip"], P.WL_SURFACE_COMMIT))
        self.tip_shown = None

    def _clear_messages(self, kind, bw, bh):
        """An invisible bw x bh surface of ours that takes input (the border, the grips)."""
        f = self.window.frame
        out = []
        pixel = self.my_globals.get("wp_single_pixel_buffer_manager_v1")
        if pixel:
            buf = self.new_id("buffer_pixel")
            out.append(msg(pixel, P.WP_SINGLE_PIXEL_CREATE_U32_RGBA, "nuuuu", buf, 0, 0, 0, 0))
            out.append(msg(f[kind], P.WL_SURFACE_ATTACH, "oii", buf, 0, 0))
        out.append(msg(f[kind + "_vp"], P.WP_VIEWPORT_SET_DESTINATION, "ii", bw, bh))
        out.append(msg(f[kind], P.WL_SURFACE_DAMAGE, "iiii", 0, 0, FULL_DAMAGE, FULL_DAMAGE))
        out.append(msg(f[kind], P.WL_SURFACE_COMMIT))
        return out

    def _backdrop_messages(self, size):
        f = self.window.frame
        pixel = self.my_globals.get("wp_single_pixel_buffer_manager_v1")
        if not size or not pixel:
            return [msg(f["backdrop"], P.WL_SURFACE_ATTACH, "oii", 0, 0, 0), msg(f["backdrop"], P.WL_SURFACE_COMMIT)]
        buf = self.new_id("buffer_pixel")
        return [msg(pixel, P.WP_SINGLE_PIXEL_CREATE_U32_RGBA, "nuuuu", buf, 0, 0, 0, 0xffffffff),
                msg(f["backdrop"], P.WL_SURFACE_ATTACH, "oii", buf, 0, 0),
                msg(f["backdrop_vp"], P.WP_VIEWPORT_SET_DESTINATION, "ii", *size),
                msg(f["backdrop"], P.WL_SURFACE_DAMAGE, "iiii", 0, 0, FULL_DAMAGE, FULL_DAMAGE),
                msg(f["backdrop"], P.WL_SURFACE_COMMIT)]

    def _redraw(self, kind):
        if not self.window or not self.window.frame or self.window.frame["sizes"].get(kind) in (None, "hidden"):
            return
        for m in self._draw(kind):
            self.to_server(m)

    def _set_cursor(self, shape, serial=None):
        mgr = self.my_globals.get("wp_cursor_shape_manager_v1")
        if not mgr or not self.pointer:
            return
        if self.cursor_dev is None:
            self.cursor_dev = self.new_id("cursor_shape_device")
            self.to_server(msg(mgr, P.WP_CURSOR_SHAPE_MANAGER_GET_POINTER, "no", self.cursor_dev, self.pointer))
        self.to_server(msg(self.cursor_dev, P.WP_CURSOR_SHAPE_DEVICE_SET_SHAPE, "uu",
                           self.enter_serial if serial is None else serial, P.CURSOR_SHAPE.get(shape, 1)))

    def _hit(self, kind, x, y):
        f = self.window.frame if self.window else None
        if not f:
            return None
        size = f["sizes"].get(kind)
        if not size or size == "hidden":
            return None
        floating = not (self.window.fill_size or self.window.fullscreen)
        if kind == "title":
            return (floating and fr.grip_edge(x, y, *size, ("top", "left", "right"))) or fr.hit_title(x, y, size[0])
        if kind == "toolbar":
            return (floating and fr.grip_edge(x, y, *size, ("right", "bottom"))) or \
                fr.hit_toolbar(x, y, size[1], self.tb_scroll)
        if kind in GRIP_KINDS:
            return fr.grip_edge(x, y, *size, ("left", "bottom"))
        return fr.border_edge(x, y, size[0], size[1])

    def _frame_hover(self, sid, x, y, entered=False):
        kind = getattr(self, "surface_kinds", {}).get(sid)
        if not kind:
            return
        action = self._hit(kind, x, y)
        cursor = P.EDGE_CURSOR.get(action, "default")
        if entered or cursor != self.cursor_shown:
            self.cursor_shown = cursor
            self._set_cursor(cursor)
        if kind not in ("title", "toolbar"):
            self.hover[kind] = action
            return
        if action == "move" or action in P.RESIZE_EDGE:
            action = None
        if self.hover.get(kind) != action:
            self.hover[kind] = action
            self._redraw(kind)
            if kind == "toolbar":
                self._tip(action)

    def _scroll_toolbar(self, sid, dy):
        f = self.window.frame if self.window else None
        size = f and f["sizes"].get("toolbar")
        if getattr(self, "surface_kinds", {}).get(sid) != "toolbar" or not size or size == "hidden":
            return
        scroll = max(0, min(fr.toolbar_scroll_max(size[1]), self.tb_scroll + dy))
        if scroll != self.tb_scroll:
            self.tb_scroll = scroll
            self._tip(None)
            self.hover["toolbar"] = self._hit("toolbar", *self.ptr_pos)
            self._redraw("toolbar")
            self._tip(self.hover["toolbar"])

    def _frame_leave(self, sid):
        kind = getattr(self, "surface_kinds", {}).get(sid)
        if kind == "toolbar":
            self._tip(None)
        if kind and self.hover.get(kind):
            self.hover[kind] = None
            if kind in ("title", "toolbar"):
                self._redraw(kind)
        if self.pressed and self.pressed[0] == kind:
            self.pressed = None

    def _frame_button(self, sid, x, y, pressed, serial):
        kind = getattr(self, "surface_kinds", {}).get(sid)
        if not kind or not self.window:
            return
        action = self._hit(kind, x, y)
        w = self.window
        if kind not in ("title", "toolbar") or action in P.RESIZE_EDGE:
            if pressed and action and self.seat:
                # The first configure may only round the undragged side. Our grip knows the axis.
                w.resize_axis = {"left": 0, "right": 0, "top": 1, "bottom": 1}.get(action)
                self.to_server(msg(w.toplevel, P.XDG_TOPLEVEL_RESIZE, "oou", self.seat, serial,
                                   P.RESIZE_EDGE[action]))
            return
        if kind == "title" and action == "move":
            if pressed:
                now = time.monotonic()
                if now - self.last_title_click < 0.4:
                    self.toggle_maximize()
                elif self.seat:
                    self.to_server(msg(w.toplevel, P.XDG_TOPLEVEL_MOVE, "ou", self.seat, serial))
                self.last_title_click = now
            return
        if pressed:
            self._tip(None)
            self.pressed = (kind, action)
            self._redraw(kind)
            return
        was = self.pressed
        self.pressed = None
        self._redraw(kind)
        if was == (kind, action) and action:
            self.do_action(action)

    def toggle_maximize(self):
        w = self.window
        if not w:
            return
        op = P.XDG_TOPLEVEL_UNSET_MAXIMIZED if w.maximized else P.XDG_TOPLEVEL_SET_MAXIMIZED
        self.to_server(msg(w.toplevel, op))

    def toggle_fullscreen(self, leave_only=False):
        w = self.window
        if not w:
            return
        if self.cfg.nested:
            if not leave_only or self.cfg.x11_fullscreen:
                self.emit("fullscreen")         # the session's X11 window
            return
        if w.fullscreen:
            self.to_server(msg(w.toplevel, P.XDG_TOPLEVEL_UNSET_FULLSCREEN))
        elif not leave_only:
            self.to_server(msg(w.toplevel, P.XDG_TOPLEVEL_SET_FULLSCREEN, "o", 0))

    def _toggle_fit(self):
        out = self.output_size()
        if not out or not self.res:
            return
        fit = min(1.0, self.fit_zoom(out[0] - 2 * fr.BORDER, out[1] - PANEL_ALLOWANCE))
        self.set_zoom(1.0 if abs((self.zoom or 1) - fit) < 0.02 else fit)

    # -- actions ----------------------------------------------------------------------------
    KEYS = {"back": [158], "home": [172], "volume_up": [115], "volume_down": [114]}

    def do_action(self, action):
        w = self.window
        if action in self.KEYS:
            self.send_keys(self.KEYS[action])
        elif action == "recents":
            # KEYCODE_APP_SWITCH (580) is dropped by the hwcomposer: the session
            # asks the daemon to write it into Android's keyboard input instead
            self.emit("action key 580")
        elif action in ("screenshot", "install", "settings", "restart"):
            self.emit("action " + action)
        elif action == "fullscreen":
            self.toggle_fullscreen()
        elif action == "rotate":
            # the session swaps the device's width and height and restarts Android (Session.rotate)
            self.emit("action rotate")
        elif action in ("zoom_in", "zoom_out"):
            self.pinch_by(1.3 if action == "zoom_in" else 1 / 1.3)
        elif action == "minimize" and w:
            self.to_server(msg(w.toplevel, P.XDG_TOPLEVEL_SET_MINIMIZED))
        elif action == "close":
            self._close_requested()

    def _close_requested(self):
        self.emit("close")
        if self.cfg.close_action != "stop" and self.window:
            self.to_server(msg(self.window.toplevel, P.XDG_TOPLEVEL_SET_MINIMIZED))

    def send_keys(self, codes, release_order=None):
        """Synthesise key presses on the HWC's wl_keyboard."""
        if not self.keyboard:
            return
        t = int(time.monotonic() * 1000) & 0xffffffff
        for code in codes:
            self.to_client(msg(self.keyboard, P.WL_KEYBOARD_EV_KEY, "uuuu", self.last_serial, t, code, 1))
        for code in (release_order or list(reversed(codes))):
            self.to_client(msg(self.keyboard, P.WL_KEYBOARD_EV_KEY, "uuuu", self.last_serial, t + 30, code, 0))


# -- I/O ----------------------------------------------------------------------------------
