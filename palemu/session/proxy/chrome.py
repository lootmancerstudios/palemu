# SPDX-License-Identifier: GPL-3.0-or-later
"""The window's frame: a title bar, a toolbar, an invisible resize border, and tooltips.

All of it is surfaces of our own, subsurfaces of the HWC's toplevel, that the HWC never hears
about: input on them is handled here and never forwarded. Pixels come from frame.py, drawn into
shared-memory buffers; the invisible parts use single-pixel buffers stretched by a viewport.
"""
import os
import time
from typing import Optional

from .. import frame as fr
from .. import wlproto as P
from ..wlproto import msg
from .common import FULL_DAMAGE, GRIP_KINDS
from .voice import HOLD_ACTIONS

HIDDEN = "hidden"           # a frame part's size while it shows nothing
DRAWN = ("title", "toolbar")                # parts with pixels; the rest are invisible strips
INPUT_PARTS = ("title", "toolbar", "border") + GRIP_KINDS
DOUBLE_CLICK_S = 0.4
TIP_GAP = 6                 # px between a tooltip and the toolbar


class ChromeMixin:
    """Builds the frame, keeps it sized to the picture, and handles the pointer on it."""

    # a tooltip shows once the pointer has rested on a button this long (s), as in GTK
    TIP_DELAY = 0.5

    # -- globals the frame needs --------------------------------------------------------------

    def _global(self, interface: str):
        """(name, version) of the compositor's newest global of an interface, or None."""
        found = None
        for name, (iface, version) in self.globals.items():
            if iface == interface:
                found = (name, version)
        return found

    def _can_frame(self) -> bool:
        return bool(self.registries) and all(
            self._global(i) for i in ("wl_compositor", "wl_subcompositor", "wl_shm", "wp_viewporter"))

    def _bind(self, interface: str, version: int):
        """Our own binding of a global, made once; None when the compositor lacks it."""
        if interface in self.my_globals:
            return self.my_globals[interface]
        found = self._global(interface)
        if not found:
            return None
        oid = self.new_id(interface)
        self.to_server(msg(next(iter(self.registries)), P.WL_REGISTRY_BIND, "usun",
                           found[0], interface, min(version, found[1]), oid))
        self.my_globals[interface] = oid
        return oid

    # -- building it --------------------------------------------------------------------------

    def _create_frame(self) -> None:
        """The frame's surfaces, once the full-UI window first shows."""
        w = self.window
        self._bind("wl_shm", 1)
        self._bind("wp_single_pixel_buffer_manager_v1", 1)
        self._bind("wp_cursor_shape_manager_v1", 1)
        f = {"sizes": {}}
        for part in ("title", "toolbar"):
            self._frame_part(f, part, w.surface)
        # around the window, under the picture: where the compositor's resize grabs start
        self._frame_part(f, "border", w.surface, below=True, viewport=True)
        # Android 11 draws on the toplevel itself, with nothing behind its picture: black there
        # when the window is bigger than the picture (maximized, fullscreen, turned)
        self._frame_part(f, "backdrop", w.surface, below=True, viewport=True)
        # resize grips just inside the picture's left and bottom edges (the title bar and the
        # toolbar grip the others): invisible strips above the picture
        for part in GRIP_KINDS:
            self._frame_part(f, part, w.surface, viewport=True)
        # the tooltip is the toolbar's child, so we commit its position; it takes no input, so
        # clicks and hover go through to what is under it
        self._frame_part(f, "tip", f["toolbar"])
        comp = self.my_globals["wl_compositor"]
        region = self.new_id("region")
        self.to_server(msg(comp, P.WL_COMPOSITOR_CREATE_REGION, "n", region))
        self.to_server(msg(f["tip"], P.WL_SURFACE_SET_INPUT_REGION, "o", region))
        self.to_server(msg(region, P.WL_REGION_DESTROY))
        # the game controls' overlay on the picture (overlay.py), above it and below the grips
        self.overlay_create(f)
        self.drawn_scale = self._out_scale()
        w.frame = f
        self.surface_kinds = {f[part]: part for part in INPUT_PARTS}

    def _frame_part(self, f: dict, part: str, parent: int, below: bool = False, viewport: bool = False):
        """One surface of the frame, a desynchronised subsurface of parent: f[part],
        f[part + "_sub"] and, with viewport, f[part + "_vp"]."""
        comp = self._bind("wl_compositor", 4)
        subc = self._bind("wl_subcompositor", 1)
        sid, sub = self.new_id("surface_" + part), self.new_id("subsurface")
        self.to_server(msg(comp, P.WL_COMPOSITOR_CREATE_SURFACE, "n", sid))
        self.to_server(msg(subc, P.WL_SUBCOMPOSITOR_GET_SUBSURFACE, "noo", sub, sid, parent))
        if below:
            self.to_server(msg(sub, P.WL_SUBSURFACE_PLACE_BELOW, "o", parent))
        self.to_server(msg(sub, P.WL_SUBSURFACE_SET_DESYNC))
        f[part], f[part + "_sub"] = sid, sub
        if viewport:
            f[part + "_vp"] = self.new_id("viewport")
            self.to_server(msg(self._bind("wp_viewporter", 1), P.WP_VIEWPORTER_GET_VIEWPORT, "no",
                               f[part + "_vp"], sid))

    # -- keeping it sized ---------------------------------------------------------------------

    def _frame_messages(self) -> list:
        """The frame's positions (the toplevel's state: they apply with its commit), and new
        pixels for any part whose size changed."""
        w = self.window
        if not w or not w.frame:
            return []
        f = w.frame
        ox, oy = self.area_origin()
        out = self._backdrop_update(f)
        bx, by = (ox, oy) if w.own_vp else (ox + self.frame_inset()[0], oy + self.frame_inset()[1])
        out.append(msg(f["backdrop_sub"], P.WL_SUBSURFACE_SET_POSITION, "ii", bx, by))
        out.extend(self.overlay_messages())
        if not self.title_h and f["sizes"].get("title") != HIDDEN:
            # nested, the X11 window manager draws one; Android 11 on Hyprland has none (title_h)
            out.extend(self._hide_part(f, "title"))
        if self.fullscreen or not self.cfg.frame:
            self._tip(None)
            for part in INPUT_PARTS:
                if f["sizes"].get(part) != HIDDEN:
                    out.extend(self._hide_part(f, part))
            return out
        # maximized or tiled, the frame hugs the window and the picture is centred inside
        dw, dh = self.fill_area() or self.content_size()
        toolbar, title, border = fr.TOOLBAR_W, self.title_h, fr.BORDER
        ix, iy = self.frame_inset()
        ox, oy = ox + ix, oy + iy               # the picture area's top-left
        if title:
            out.append(msg(f["title_sub"], P.WL_SUBSURFACE_SET_POSITION, "ii", ox, oy - title))
        out.append(msg(f["toolbar_sub"], P.WL_SUBSURFACE_SET_POSITION, "ii", ox + dw, oy))
        out.append(msg(f["border_sub"], P.WL_SUBSURFACE_SET_POSITION, "ii", ox - border, oy - title - border))
        if title and self._resized(f, "title", (dw + toolbar, title)):
            self._draw("title")
        if self._resized(f, "toolbar", (toolbar, dh)):
            self._draw("toolbar")
        if not self.cfg.resize_edges:
            for part in ("border",) + GRIP_KINDS:
                if f["sizes"].get(part) != HIDDEN:
                    out.extend(self._hide_part(f, part))
            return out
        if self._resized(f, "border", (dw + toolbar + 2 * border, dh + title + 2 * border)):
            out.extend(self._clear_messages("border", *f["sizes"]["border"]))
        out.extend(self._grip_messages(f, ox, oy, dw, dh))
        return out

    @staticmethod
    def _resized(f: dict, part: str, size) -> bool:
        """Record a part's new size; True if it changed."""
        if f["sizes"].get(part) == size:
            return False
        f["sizes"][part] = size
        return True

    def _grip_messages(self, f: dict, ox: int, oy: int, dw: int, dh: int) -> list:
        """The resize grips inside the picture's edges; none while the compositor sizes the window."""
        out = []
        g = fr.GRIP
        for part, pos, size in (("grip_left", (ox, oy), (g, dh)), ("grip_bottom", (ox, oy + dh - g), (dw, g))):
            if self.window.fill_size:
                size = HIDDEN
            else:
                out.append(msg(f[part + "_sub"], P.WL_SUBSURFACE_SET_POSITION, "ii", *pos))
            if self._resized(f, part, size):
                out.extend(self._hide_part(f, part) if size == HIDDEN else self._clear_messages(part, *size))
        return out

    def _backdrop_update(self, f: dict) -> list:
        """The black backdrop behind the picture's area, when its size changed.

        Android 11 draws on its toplevel, with nothing behind its picture. Later Androids give their
        toplevel a one-pixel black buffer stretched to the window, but Hyprland keeps a surface
        at the size it had when its buffer was attached and the HWC never attaches it again: a
        window that opened small and grew showed through (blurred desktop) beyond its first size.
        The backdrop gets a new buffer at each size, so it covers the area whatever the
        compositor does with the toplevel."""
        w = self.window
        if w.own_vp:
            size = self.fill_area() if not w.fullscreen else None
        else:
            size = self.fill_area() or self.content_size()
        if f["sizes"].get("backdrop") == size:
            return []
        f["sizes"]["backdrop"] = size
        return self._backdrop_messages(size)

    @staticmethod
    def _hide_part(f: dict, part: str) -> list:
        f["sizes"][part] = HIDDEN
        return [msg(f[part], P.WL_SURFACE_ATTACH, "oii", 0, 0, 0), msg(f[part], P.WL_SURFACE_COMMIT)]

    # -- pixels -------------------------------------------------------------------------------

    def _out_scale(self) -> int:
        out = self.outputs.get(self.surface_output) or {}
        return max(1, out.get("scale", 1))

    def scale_changed(self) -> None:
        """The window may show on a monitor of another scale now (it first shows before anyone says
        which): what we drew is drawn again at that scale, or it would be blurred."""
        scale = self._out_scale()
        if not self.window or not self.window.frame or scale == self.drawn_scale:
            return
        self.drawn_scale = scale
        self._redraw("title")
        self._redraw("toolbar")
        if self.tip_shown:
            self._show_tip(self.tip_shown)
        if self.ovl_shown:
            self.overlay_changed()
        if self.voice_pill:
            self._voice_draw()

    def _draw(self, part: str) -> list:
        """Render the title bar or the toolbar at its current size, hover and press."""
        f = self.window.frame
        size = f["sizes"].get(part)
        if not size or size == HIDDEN:
            return []
        scale = self._out_scale()
        hover = self.hover.get(part)
        pressed = self.pressed[1] if self.pressed and self.pressed[0] == part else None
        if part == "title":
            pixels = fr.render_title(size[0], scale, fr.title_text(self.cfg.name, self.cfg.id),
                                     self.cfg.theme, hover, pressed)
        else:
            self.tb_scroll = min(self.tb_scroll, fr.toolbar_scroll_max(size[1]))
            pixels = fr.render_toolbar(size[1], scale, self.cfg.theme, hover, pressed,
                                       fullscreen=self.window.fullscreen, scroll=self.tb_scroll,
                                       active="voice" if self.voice_on else None,
                                       ring=self.voice_level_ring() or 0.0)
        self._attach(f[part], *pixels, scale)
        return []

    def _redraw(self, part: str) -> None:
        if not self.window or not self.window.frame or self.window.frame["sizes"].get(part) in (None, HIDDEN):
            return
        for m in self._draw(part):
            self.to_server(m)

    def _attach(self, sid: int, data: bytes, pw: int, ph: int, stride: int, scale: int) -> None:
        """Show pixels on one of our surfaces through a new shared-memory buffer."""
        fd = os.memfd_create("palemu-frame", os.MFD_CLOEXEC)
        os.write(fd, data)
        pool, buf = self.new_id("pool"), self.new_id("buffer_shm")
        # all of it through the injection queue, in order, so the pool's fd reaches the compositor
        # no later than create_pool itself
        self.to_server(msg(self.my_globals.get("wl_shm"), P.WL_SHM_CREATE_POOL, "ni", pool, len(data)), fds=[fd])
        for m in (msg(pool, P.WL_SHM_POOL_CREATE_BUFFER, "niiiiu", buf, 0, pw, ph, stride, P.WL_SHM_FORMAT_ARGB8888),
                  msg(pool, P.WL_SHM_POOL_DESTROY),
                  msg(sid, P.WL_SURFACE_SET_BUFFER_SCALE, "i", scale),
                  msg(sid, P.WL_SURFACE_ATTACH, "oii", buf, 0, 0),
                  msg(sid, P.WL_SURFACE_DAMAGE, "iiii", 0, 0, FULL_DAMAGE, FULL_DAMAGE),
                  msg(sid, P.WL_SURFACE_COMMIT)):
            self.to_server(m)

    def _pixel_buffer(self, rgba) -> tuple:
        """(messages, buffer id) for a one-pixel buffer of one colour, or ([], None) without the
        single-pixel protocol."""
        maker = self.my_globals.get("wp_single_pixel_buffer_manager_v1")
        if not maker:
            return [], None
        buf = self.new_id("buffer_pixel")
        return [msg(maker, P.WP_SINGLE_PIXEL_CREATE_U32_RGBA, "nuuuu", buf, *rgba)], buf

    def _clear_messages(self, part: str, bw: int, bh: int) -> list:
        """An invisible bw x bh surface of ours that still takes input (the border, the grips)."""
        f = self.window.frame
        out, buf = self._pixel_buffer((0, 0, 0, 0))
        if buf:
            out.append(msg(f[part], P.WL_SURFACE_ATTACH, "oii", buf, 0, 0))
        out += [msg(f[part + "_vp"], P.WP_VIEWPORT_SET_DESTINATION, "ii", bw, bh),
                msg(f[part], P.WL_SURFACE_DAMAGE, "iiii", 0, 0, FULL_DAMAGE, FULL_DAMAGE),
                msg(f[part], P.WL_SURFACE_COMMIT)]
        return out

    def _backdrop_messages(self, size) -> list:
        f = self.window.frame
        out, buf = self._pixel_buffer((0, 0, 0, 0xffffffff)) if size else ([], None)
        if not buf:
            return [msg(f["backdrop"], P.WL_SURFACE_ATTACH, "oii", 0, 0, 0), msg(f["backdrop"], P.WL_SURFACE_COMMIT)]
        return out + [msg(f["backdrop"], P.WL_SURFACE_ATTACH, "oii", buf, 0, 0),
                      msg(f["backdrop_vp"], P.WP_VIEWPORT_SET_DESTINATION, "ii", *size),
                      msg(f["backdrop"], P.WL_SURFACE_DAMAGE, "iiii", 0, 0, FULL_DAMAGE, FULL_DAMAGE),
                      msg(f["backdrop"], P.WL_SURFACE_COMMIT)]

    def _own_object_event(self, obj: int, op: int, payload: bytes) -> None:
        """An event for an object of ours: a frame buffer the compositor is done with."""
        kind = self.mine.get(obj)
        if kind == "relative_pointer" and op == 0:                 # relative_motion: aiming
            self.controls_relative_event(payload)
            return
        if kind == "xdg_output":
            self.xdg_output_event(obj, op, payload)
            return
        if kind in ("buffer_shm", "buffer_pixel") and op == 0:     # wl_buffer.release
            # destroyed once: Hyprland can release a buffer twice, and a second destroy (before the
            # compositor's delete_id) names a dead object, which ends the connection
            self.mine[obj] = kind + " (destroyed)"
            self.to_server(msg(obj, P.WL_BUFFER_DESTROY))

    # -- the pointer on the frame -------------------------------------------------------------

    def _set_cursor(self, shape: str, serial: Optional[int] = None) -> None:
        """One of the desktop's own cursors (wp_cursor_shape_v1), when the compositor has them."""
        manager = self.my_globals.get("wp_cursor_shape_manager_v1")
        if not manager or not self.pointer:
            return
        if self.cursor_dev is None:
            self.cursor_dev = self.new_id("cursor_shape_device")
            self.to_server(msg(manager, P.WP_CURSOR_SHAPE_MANAGER_GET_POINTER, "no", self.cursor_dev, self.pointer))
        self.to_server(msg(self.cursor_dev, P.WP_CURSOR_SHAPE_DEVICE_SET_SHAPE, "uu",
                           self.enter_serial if serial is None else serial, P.CURSOR_SHAPE.get(shape, 1)))

    def _hit(self, part: str, x: float, y: float) -> Optional[str]:
        """What is under (x, y) on a part of the frame: a button, "move", or a resize edge."""
        f = self.window.frame if self.window else None
        size = f and f["sizes"].get(part)
        if not size or size == HIDDEN:
            return None
        floating = not (self.window.fill_size or self.window.fullscreen)
        if part in DRAWN:
            edges = ("top", "left", "right") if part == "title" else ("right", "bottom")
            return (floating and fr.grip_edge(x, y, *size, edges)) or self._button_at(part, x, y)
        if part in GRIP_KINDS:
            return fr.grip_edge(x, y, *size, ("left", "bottom"))
        return fr.border_edge(x, y, size[0], size[1])

    def _button_at(self, part: str, x: float, y: float) -> Optional[str]:
        """The button of the title bar or the toolbar at (x, y) as it is drawn, under the resize
        edges too, or "move"; None outside."""
        size = self.window.frame["sizes"].get(part)
        if not size or size == HIDDEN:
            return None
        return fr.hit_title(x, y, size[0]) if part == "title" else fr.hit_toolbar(x, y, size[1], self.tb_scroll)

    def _part_of(self, sid: int) -> Optional[str]:
        return getattr(self, "surface_kinds", {}).get(sid)

    def _frame_hover(self, sid: int, x: float, y: float, entered: bool = False) -> None:
        part = self._part_of(sid)
        if not part:
            return
        action = self._hit(part, x, y)
        cursor = P.EDGE_CURSOR.get(action, "default")
        if entered or cursor != self.cursor_shown:
            self.cursor_shown = cursor
            self._set_cursor(cursor)
        if part not in DRAWN:
            self.hover[part] = action
            return
        if action == "move" or action in P.RESIZE_EDGE:
            action = None                               # only buttons light up
        if self.hover.get(part) != action:
            self.hover[part] = action
            self._redraw(part)
            if part == "toolbar":
                self._tip(action)

    def _scroll_toolbar(self, sid: int, dy: float) -> None:
        """The wheel scrolls a toolbar too tall for its window."""
        f = self.window.frame if self.window else None
        size = f and f["sizes"].get("toolbar")
        if self._part_of(sid) != "toolbar" or not size or size == HIDDEN:
            return
        scroll = max(0, min(fr.toolbar_scroll_max(size[1]), self.tb_scroll + dy))
        if scroll != self.tb_scroll:
            self.tb_scroll = scroll
            self._tip(None)
            self.hover["toolbar"] = self._hit("toolbar", *self.ptr_pos)
            self._redraw("toolbar")
            self._tip(self.hover["toolbar"])

    def _frame_leave(self, sid: int) -> None:
        part = self._part_of(sid)
        if part == "toolbar":
            self._tip(None)
        if part and self.hover.get(part):
            self.hover[part] = None
            if part in DRAWN:
                self._redraw(part)
        if self.pressed and self.pressed[0] == part:
            was, self.pressed = self.pressed, None
            if was[1] in HOLD_ACTIONS:
                self.hold_end(was[1], over=False)

    def _frame_button(self, sid: int, x: float, y: float, pressed: bool, serial: int) -> None:
        """A click on the frame: a resize or move grab, a double click on the title, or a button
        (which acts on release, over the button it was pressed on)."""
        part = self._part_of(sid)
        if not part or not self.window:
            return
        if not pressed:
            self._frame_released(part, x, y)
            return
        action = self._hit(part, x, y)
        if part not in DRAWN or action in P.RESIZE_EDGE:
            if action:
                self._start_resize(action, serial)
            return
        if part == "title" and action == "move":
            self._title_pressed(serial)
            return
        self._tip(None)
        self.pressed = (part, action)
        self._redraw(part)
        if action in HOLD_ACTIONS:
            self.hold_start(action)        # held, not clicked: it acts while down (voice.py)

    def _frame_released(self, part: str, x: float, y: float) -> None:
        """The button pressed on the frame, if one was, is let go at (x, y): it acts there only."""
        was, self.pressed = self.pressed, None
        if not was or not self.window.frame:
            return
        over = part == was[0] and self._button_at(part, x, y) == was[1]
        self._redraw(was[0])
        if was[1] in HOLD_ACTIONS:
            self.hold_end(was[1], over=over)
        elif over and was[1]:
            self.do_action(was[1])

    def _start_resize(self, edge: str, serial: int) -> None:
        if not self.seat:
            return
        w = self.window
        # the first configure may only round the side not dragged: our grip knows the axis
        w.resize_axis = {"left": 0, "right": 0, "top": 1, "bottom": 1}.get(edge)
        self.to_server(msg(w.toplevel, P.XDG_TOPLEVEL_RESIZE, "oou", self.seat, serial, P.RESIZE_EDGE[edge]))

    def _title_pressed(self, serial: int) -> None:
        """A double click maximizes; a press otherwise starts a move."""
        now = time.monotonic()
        if now - self.last_title_click < DOUBLE_CLICK_S:
            self.toggle_maximize()
        elif self.seat:
            self.to_server(msg(self.window.toplevel, P.XDG_TOPLEVEL_MOVE, "ou", self.seat, serial))
        self.last_title_click = now

    # -- tooltips -----------------------------------------------------------------------------

    def _tip(self, action: Optional[str]) -> None:
        """The hovered toolbar button changed: its tooltip after TIP_DELAY, or at once when one is
        already up (moving along the toolbar), as in GTK."""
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

    def _show_tip(self, action: str) -> bool:
        """Show a button's tooltip left of the toolbar, level with it. True if shown."""
        f = self.window.frame if self.window else None
        size = f and f["sizes"].get("toolbar")
        spans = [(y0, y1) for a, y0, y1 in fr.toolbar_layout(size[1], self.tb_scroll)
                 if a == action] if size and size != HIDDEN else []
        if not spans:
            return False
        text = fr.TOOLTIPS[action]
        tw, th = fr.tooltip_size(text)
        scale = self._out_scale()
        y = int((sum(spans[0]) - th) // 2)       # whole pixels: wheel scrolling leaves fractions
        self.to_server(msg(f["tip_sub"], P.WL_SUBSURFACE_SET_POSITION, "ii", -tw - TIP_GAP, y))
        self.to_server(msg(f["toolbar"], P.WL_SURFACE_COMMIT))         # applies the position
        self._attach(f["tip"], *fr.render_tooltip(text, scale), scale)
        self.tip_shown = action
        return True

    def _hide_tip(self) -> None:
        f = self.window.frame if self.window else None
        if f:
            self.to_server(msg(f["tip"], P.WL_SURFACE_ATTACH, "oii", 0, 0, 0))
            self.to_server(msg(f["tip"], P.WL_SURFACE_COMMIT))
        self.tip_shown = None
