# SPDX-License-Identifier: GPL-3.0-or-later
"""Where Android's picture goes: its zoom, its rotation, and the window's size and placement.

Android draws at its own resolution (``res``) in its display's natural orientation. The proxy
shows that picture scaled by ``zoom`` and turned upright, inside a frame of our own, and lays
the HWC's surfaces out to match. Everything here is arithmetic on that model, plus the messages
that apply it to the compositor.
"""
import math
import time
from typing import Optional

from .. import frame as fr
from .. import wlproto as P
from ..wlproto import msg
from .common import PANEL_ALLOWANCE, ZOOM_MAX, ZOOM_MIN, rotate, rotate_rect

Size = tuple[int, int]
Point = tuple[int, int]

UNSET_SOURCE = (-256,) * 4      # wp_viewport.set_source(-1, -1, -1, -1) in wl_fixed: no crop


def clamp_zoom(z: float) -> float:
    return max(ZOOM_MIN, min(ZOOM_MAX, z))


def at_least_one(w: float, h: float, rounding=round) -> Size:
    """A size the compositor accepts: whole pixels, never zero."""
    return max(1, int(rounding(w))), max(1, int(rounding(h)))


class GeometryMixin:
    """The picture's layout, and the messages that apply it."""

    # Android's display has to keep a new monitor mode this long before it follows it (seconds):
    # display hotplugs in quick succession crash Android 13's SurfaceFlinger
    FOLLOW_DELAY = 1.0

    # -- the model ----------------------------------------------------------------------------

    @property
    def fullscreen(self) -> bool:
        """The window is fullscreen, or (nested) the session's X11 window is: no frame then."""
        return bool(self.window and (self.window.fullscreen or self.cfg.x11_fullscreen))

    @property
    def framed(self) -> bool:
        return bool(self.cfg.frame and self.window and self.window.frame and not self.fullscreen)

    @property
    def title_h(self) -> int:
        # nested, the X11 window manager draws the title bar. Android 11's title bar sits above its
        # picture, outside the toplevel surface, where Hyprland shows nothing (centre_by_geometry)
        if self.cfg.nested or (self.window and self.window.own_vp and not getattr(self.cfg, "centre_by_geometry", True)):
            return 0
        return fr.TITLE_H

    def frame_extent(self) -> Size:
        """What the frame adds to the picture: the toolbar's width and the title bar's height."""
        return (fr.TOOLBAR_W, self.title_h) if self.framed else (0, 0)

    def frame_inside(self) -> bool:
        """The HWC's toplevel surface spans the frame too, with the picture below the title bar.

        Compositors route input by the toplevel surface's bounds (Hyprland strictly), so a frame
        hanging outside them misses most clicks. Android 11 draws its picture on the toplevel
        itself, which can't be stretched over the frame: there the frame stays outside.
        """
        return bool(self.framed and not self.window.own_vp)

    def frame_inset(self) -> Point:
        """Where the picture's area starts in the toplevel surface: below the title bar when the
        frame is inside it."""
        return (0, self.title_h) if self.frame_inside() else (0, 0)

    @property
    def turn(self) -> int:
        """The wl_output transform that shows Android's picture upright.

        Android's ROTATION_90 is its picture turned 90 degrees clockwise in the display's natural
        orientation, so the compositor turns it back by 270 (transform 3). Compositors without
        wl_compositor 2 can't turn buffers: the picture stays as Android draws it.
        """
        return (4 - self.cfg.rotation) % 4 if self.comp_version >= 2 else 0

    def _sideways(self, w, h):
        """(w, h) as the turned picture shows them: swapped when it is a quarter turn round."""
        return (h, w) if self.turn & 1 else (w, h)

    def view(self) -> Optional[Size]:
        """Android's resolution the way the picture shows it."""
        return self._sideways(*self.res) if self.res else self.res

    def content_size(self) -> Size:
        """The picture's size on screen: the view at the current zoom."""
        rw, rh = self.view() or (0, 0)
        z = self.zoom or 1.0
        return at_least_one(rw * z, rh * z)

    def fill_area(self) -> Optional[Size]:
        """The region the picture is centred in when the compositor sets the window's size
        (fullscreen, maximized, tiled), without the frame; None while the window floats."""
        w = self.window
        if not w:
            return None
        if w.fullscreen and w.fs_size:
            return w.fs_size
        if w.fill_size:
            toolbar, title = self.frame_extent()
            return max(1, w.fill_size[0] - toolbar), max(1, w.fill_size[1] - title)
        return None

    def centre_offset(self) -> Point:
        """How far the picture sits from the fill area's top-left, centred in it."""
        area = self.fill_area()
        if not area or not self.res:
            return 0, 0
        dw, dh = self.content_size()
        return max(0, (area[0] - dw) // 2), max(0, (area[1] - dh) // 2)

    def content_offset(self) -> Point:
        """Where the HWC's subsurfaces go in its toplevel surface."""
        # Android 11 draws on the toplevel itself, which can't move: area_origin moves the rest
        if self.window and self.window.own_vp:
            return 0, 0
        cx, cy = self.centre_offset()
        ix, iy = self.frame_inset()
        return cx + ix, cy + iy

    def area_origin(self) -> Point:
        """The fill area's top-left in the toplevel surface.

        Android 11 draws its picture on the toplevel, which can't move, so the window geometry and
        the frame move around it instead. Not in fullscreen: GNOME centres a fullscreen window's
        surfaces on black itself, and would centre our offset backdrop rather than the picture.
        """
        w = self.window
        if not w or not w.own_vp or w.fullscreen or not getattr(self.cfg, "centre_by_geometry", True):
            return 0, 0
        cx, cy = self.centre_offset()
        return -cx, -cy

    def geometry(self) -> tuple[int, int, int, int]:
        """The window geometry (xdg_surface.set_window_geometry): picture plus frame."""
        w = self.window
        ox, oy = self.area_origin()
        if w and w.fullscreen and w.fs_size:
            return ox, oy, w.fs_size[0], w.fs_size[1]
        aw, ah = self.fill_area() or self.content_size()
        toolbar, title = self.frame_extent()
        if self.frame_inside():
            return 0, 0, aw + toolbar, ah + title
        return ox, oy - title, aw + toolbar, ah + title

    # -- mapping between the picture and Android ----------------------------------------------

    def turned_pos(self, s) -> Point:
        """Where a subsurface the HWC placed in Android's frame lands in the turned picture."""
        x, y = s.req_pos
        if not self.turn or not self.res:
            return x, y
        # shortcut: a subsurface without a viewport counts as a point; the HWC's all have one
        w, h = s.req_dest or (0, 0)
        return rotate_rect(x, y, w, h, *self.res, self.turn)[:2]

    def turned_src(self, src):
        """A viewport source (wl_fixed x, y, w, h) in the turned buffer's coordinates."""
        if self.turn & 1 and src != UNSET_SOURCE:
            # shortcut: exact for crops at the origin (the framebuffer target); a compositing
            # HWC's other crops land on the mirrored region, still inside the buffer
            return src[1], src[0], src[3], src[2]
        return src

    def turned_transform(self, t: int) -> int:
        """A buffer transform the HWC asked for, with our turn added (flips kept)."""
        return (t & 4) | ((t + self.turn) & 3)

    def scaled_dest(self, sid: int, w: int, h: int) -> Size:
        """The on-screen size of a surface the HWC sized (w, h) in Android's pixels."""
        if self.window and sid == self.window.surface:
            aw, ah = self.fill_area() or self.content_size()
            if self.frame_inside():
                toolbar, title = self.frame_extent()
                return aw + toolbar, ah + title
            return aw, ah
        w, h = self._sideways(w, h)
        z = self.zoom or 1.0
        return at_least_one(w * z, h * z, math.ceil)       # up: no seam between layers

    def scaled_pos(self, x: int, y: int) -> Point:
        """A subsurface position in Android's pixels, on screen."""
        z = self.zoom or 1.0
        cx, cy = self.content_offset()
        return int(round(x * z)) + cx, int(round(y * z)) + cy

    def view_point(self, sid: int, x: float, y: float) -> tuple:
        """A position on one of the compositor's surfaces, in Android's pixels as the picture
        shows them (upright): where on the game the pointer is."""
        z = self.zoom or 1.0
        if self.window and sid == self.window.surface:
            cx, cy = self.content_offset()
            return (x - cx) / z, (y - cy) / z
        s = self.surfaces.get(sid)
        px, py = self.turned_pos(s) if s is not None and s.req_pos is not None else (0, 0)
        return x / z + px, y / z + py

    def unscale_point(self, sid: int, x_fixed: int, y_fixed: int, pointer: bool = False):
        """A position on one of the compositor's surfaces, as the HWC expects it: Android's pixels,
        in the natural orientation (Android's input reader turns input itself)."""
        x, y = P.fixed_to_float(x_fixed), P.fixed_to_float(y_fixed)
        on_window = bool(self.window and sid == self.window.surface)
        if on_window:
            cx, cy = self.content_offset()
            x, y = x - cx, y - cy
            if self.res:
                # the letterbox round the picture is no part of Android's display
                dw, dh = self.content_size()
                x, y = min(max(x, 0.0), dw - 0.01), min(max(y, 0.0), dh - 0.01)
        z = self.zoom or 1.0
        x, y = x / z, y / z
        # Android 11's mouse isn't orientation-aware: it takes positions in the turned frame
        if self.turn and self.res and not (pointer and self.cfg.logical_pointer):
            # the HWC adds a layer's offset itself, so positions are relative to the surface; one
            # destroyed before its leave event counts as the whole display
            size = None if on_window else getattr(self.surfaces.get(sid), "req_dest", None)
            rw, rh = self._sideways(*(size or self.res))
            x, y = rotate(x, y, rw, rh, (4 - self.turn) % 4)
        return P.float_to_fixed(x), P.float_to_fixed(y)

    # -- zoom ---------------------------------------------------------------------------------

    def output_size(self) -> Optional[Size]:
        """The logical size of the monitor the window is on (the largest one before it is shown):
        what the compositor says it is, else its mode, turned as the monitor is, at its scale.
        wl_output rounds a fractional scale up (125% is 2), so that alone makes a monitor too small."""
        out = self.outputs.get(self.surface_output)
        if out is None and self.outputs:
            out = max(self.outputs.values(), key=lambda o: (o.get("mode") or (0, 0))[0] * (o.get("mode") or (0, 0))[1])
        if not out or not out.get("mode"):
            return None
        scale, (w, h) = max(1, out.get("scale", 1)), out["mode"]
        if out.get("transform", 0) & 1:
            w, h = h, w
        logical = out.get("logical")
        # GNOME without fractional scaling gives the mode there, whatever the scale
        if logical and min(logical) > 0 and not (scale > 1 and logical == (w, h)):
            return logical
        return w // scale, h // scale

    def fit_zoom(self, avail_w: int, avail_h: int) -> float:
        """The zoom at which the picture and its frame fill (avail_w, avail_h)."""
        if not self.res:
            return 1.0
        toolbar, title = (fr.TOOLBAR_W, self.title_h) if (self.cfg.frame and not self.fullscreen) else (0, 0)
        vw, vh = self.view()
        return clamp_zoom(min((avail_w - toolbar) / vw, (avail_h - title) / vh))

    def initial_zoom(self) -> float:
        """The device's zoom setting, or (auto) the largest at which it fits on the monitor,
        never above 100%."""
        if self.cfg.zoom not in (None, "", "auto"):
            return clamp_zoom(float(self.cfg.zoom) / 100.0)
        out = self.output_size()
        if not out or not self.res:
            return 1.0
        return min(1.0, self.fit_zoom(out[0] - 2 * fr.BORDER, out[1] - PANEL_ALLOWANCE))

    def set_zoom(self, z: float, report: bool = True) -> None:
        if not self.res:
            return
        self.zoom = clamp_zoom(z)
        self.request_apply()
        if report:
            self._report_zoom()

    def _report_zoom(self) -> None:
        """Tell the session, which saves it as the device's zoom."""
        if self.zoom:
            self.emit("zoom {}".format(int(round(self.zoom * 100))))

    def _refit(self) -> None:
        """A window the compositor sizes fits its new size; a floating one keeps its zoom."""
        w = self.window
        if w and (w.fs_size or w.fill_size):
            self.zoom = self.fit_zoom(*(w.fs_size or w.fill_size))

    def rotated(self) -> None:
        """Android turned its display (cfg.rotation): turn the picture and the window with it."""
        self._refit()
        self.request_apply()

    # -- following the monitor (match-display devices) ----------------------------------------

    def monitor_mode(self) -> Optional[Size]:
        """The mode of the monitor showing the window, for a device that matches its display."""
        w = self.window
        if self.match and w and w.committed and not self.cfg.nested:
            return self.outputs.get(self.surface_output, {}).get("mode")
        return None

    def follow_display(self) -> None:
        """Schedule Android's display to take its monitor's mode, once that mode has held.

        Android's display then follows the monitor (a Moonlight client setting the host's
        resolution, say). The HWC hotplugs its display at the size of any sized configure, so it
        gets one once a new mode has held for FOLLOW_DELAY, with the states it last had. From then on
        the HWC ignores wl_output modes, so with several monitors the window's is the one that
        counts. Not nested: Weston's output is our own window there.
        shortcut: a monitor turned to portrait still gives its landscape mode; swap it by the
        output's transform if users ask.
        """
        mode = self.monitor_mode()
        if not mode or mode == self.res:
            self.follow_due = None
        elif not self.follow_due or self.follow_due[1] != mode:
            self.follow_due = (time.monotonic() + self.FOLLOW_DELAY, mode)

    def _apply_monitor_mode(self) -> bool:
        """follow_display's change, now that it is due. True if messages were queued."""
        w, mode = self.window, self.monitor_mode()
        if not mode or mode == self.res:
            return False
        self.res = mode
        self.to_client(msg(w.toplevel, P.XDG_TOPLEVEL_EV_CONFIGURE, "iia", mode[0], mode[1], w.raw_states))
        # refit as a new window does, or to the size the compositor gives; never saved as the zoom
        if w.fs_size or w.fill_size:
            self._refit()
        else:
            self.zoom = self.initial_zoom()
        self.request_apply()
        return True

    # -- applying the layout ------------------------------------------------------------------

    def _window_mapped(self) -> None:
        """The full-UI toplevel's first commit: the frame appears and the layout is applied."""
        if self.zoom is None:
            self.zoom = self.initial_zoom()
        if self.cfg.frame and self._can_frame():
            self._create_frame()
        self.request_apply()
        self.follow_display()

    def apply_now(self) -> None:
        # built now, so the surfaces' dirty flags account for everything the HWC has sent
        for m in self._layout_messages():
            self.to_server(m)

    def _layout_messages(self, commit: bool = True) -> list:
        """Messages that bring every surface of the picture, and the frame, up to date."""
        w = self.window
        if not w or not self.res or self.zoom is None:
            return []
        top = self.surfaces.get(w.surface)
        if top is None:
            return []
        turning = bool(self.turn or self.shown_turn)
        self.shown_turn = self.turn
        out = self._top_layout(top, turning)
        for cid in top.children:
            child = self.surfaces.get(cid)
            if child and child.parent == top.id:
                out.extend(self._child_layout(child, turning, commit))
        if w.req_geometry is not None or w.committed:
            out.append(msg(w.xdg_surface, P.XDG_SURFACE_SET_WINDOW_GEOMETRY, "iiii", *self.geometry()))
        out.extend(self._frame_messages())
        if commit and not top.dirty:
            out.append(msg(top.id, P.WL_SURFACE_COMMIT))
        return out

    def _top_layout(self, top, turning: bool) -> list:
        """The toplevel surface's turn and size."""
        w = self.window
        out = self._rotation_messages(top) if turning else []
        if top.viewport and top.req_dest:
            out.append(msg(top.viewport, P.WP_VIEWPORT_SET_DESTINATION, "ii", *self.scaled_dest(top.id, *top.req_dest)))
        elif not top.viewport and (w.own_vp or self._make_own_viewport()):
            out.append(msg(w.own_vp, P.WP_VIEWPORT_SET_DESTINATION, "ii", *self.content_size()))
        return out

    def _child_layout(self, child, turning: bool, commit: bool) -> list:
        """One of the HWC's subsurfaces: its turn, place and size, and a commit when it changed
        and the HWC has nothing pending on it (committing would take that along too early)."""
        out = self._rotation_messages(child) if turning else []
        if child.sub and child.req_pos is not None:
            out.append(msg(child.sub, P.WL_SUBSURFACE_SET_POSITION, "ii", *self.scaled_pos(*self.turned_pos(child))))
        sized = bool(child.viewport and child.req_dest)
        if sized:
            out.append(msg(child.viewport, P.WP_VIEWPORT_SET_DESTINATION, "ii",
                           *self.scaled_dest(child.id, *child.req_dest)))
        if commit and not child.dirty and (turning or sized):
            out.append(msg(child.id, P.WL_SURFACE_COMMIT))
        return out

    def _rotation_messages(self, s) -> list:
        """The buffer transform, and viewport source, a surface needs for the current turn."""
        out = [msg(s.id, P.WL_SURFACE_SET_BUFFER_TRANSFORM, "i", self.turned_transform(s.req_transform))]
        if s.viewport and s.req_src:
            out.append(msg(s.viewport, P.WP_VIEWPORT_SET_SOURCE, "iiii", *self.turned_src(s.req_src)))
        return out

    def _make_own_viewport(self):
        """Android 11's HWC draws on its toplevel and scales nothing: zooming needs a viewport of
        ours there. Its id, or None without wp_viewporter."""
        viewporter = self._bind("wp_viewporter", 1)
        if viewporter:
            self.window.own_vp = self.new_id("viewport")
            self.to_server(msg(viewporter, P.WP_VIEWPORTER_GET_VIEWPORT, "no", self.window.own_vp, self.window.surface))
        return self.window.own_vp
