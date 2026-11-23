# SPDX-License-Identifier: GPL-3.0-or-later
import math
import time
from .. import frame as fr
from .. import wlproto as P
from ..wlproto import msg
from .common import PANEL_ALLOWANCE, ZOOM_MAX, ZOOM_MIN, rotate, rotate_rect


class GeometryMixin:
    """Where the picture goes: zoom, rotation, the window's size and placement."""

    # -- geometry model -------------------------------------------------------------
    @property
    def framed(self):
        return bool(self.cfg.frame and self.window and self.window.frame and not self.fullscreen)

    @property
    def fullscreen(self):
        """The toplevel is, or (nested) the session's X11 window is: no frame."""
        return bool(self.window and (self.window.fullscreen or self.cfg.x11_fullscreen))

    @property
    def title_h(self):
        return 0 if self.cfg.nested else fr.TITLE_H

    def frame_extent(self):
        return (fr.TOOLBAR_W, self.title_h) if self.framed else (0, 0)

    @property
    def turn(self):
        """wl_output transform that shows Android's picture upright. Android draws in its
        display's natural orientation; its ROTATION_90 is the picture turned 90 degrees clockwise
        there, so the compositor turns it back (transform 3: 270 degrees clockwise)."""
        return (4 - self.cfg.rotation) % 4 if self.comp_version >= 2 else 0

    def view(self):
        """Android's resolution as the picture is shown: res, turned with Android's display."""
        if self.res and self.turn & 1:
            return self.res[1], self.res[0]
        return self.res

    def turned_pos(self, s):
        """Where a subsurface the HWC placed in Android's frame goes in the turned picture."""
        x, y = s.req_pos
        if not self.turn or not self.res:
            return x, y
        # ponytail: a subsurface without a viewport counts as a point; the HWC's have viewports
        w, h = s.req_dest or (0, 0)
        return rotate_rect(x, y, w, h, *self.res, self.turn)[:2]

    def turned_src(self, src):
        """A viewport source (wl_fixed) in the turned buffer's coordinates."""
        if self.turn & 1 and src != (-256,) * 4:
            # ponytail: exact for crops at the origin (the framebuffer target); a compositing
            # HWC's other crops land on the mirrored region, still inside the buffer
            return src[1], src[0], src[3], src[2]
        return src

    def turned_transform(self, t):
        return (t & 4) | ((t + self.turn) & 3)

    def content_size(self):
        z = self.zoom or 1.0
        rw, rh = self.view() or (0, 0)
        return max(1, int(round(rw * z))), max(1, int(round(rh * z)))

    def area(self):
        """Size of the region the content is centred in (the HWC toplevel's size) when the
        compositor dictates the window size (fullscreen, maximized, tiled); else None."""
        w = self.window
        if not w:
            return None
        if w.fullscreen and w.fs_size:
            return w.fs_size
        if w.fill_size:
            b, t = self.frame_extent()
            return max(1, w.fill_size[0] - b), max(1, w.fill_size[1] - t)
        return None

    def centring(self):
        """How far the picture is from the area's top-left when it is centred in the area."""
        a = self.area()
        if not a or not self.res:
            return 0, 0
        dw, dh = self.content_size()
        return max(0, (a[0] - dw) // 2), max(0, (a[1] - dh) // 2)

    def content_offset(self):
        """Where the HWC's subsurfaces go in the toplevel surface (see area_origin for Android 11)."""
        return (0, 0) if self.window and self.window.own_vp else self.centring()

    def area_origin(self):
        """The area's top-left in the toplevel surface. Android 11 draws its picture on the toplevel
        itself, which can't move: the window (geometry and frame) moves around it instead. Not in
        fullscreen: GNOME centres a fullscreen window's surfaces on black itself, and would centre
        our offset backdrop instead of the picture."""
        if not self.window or not self.window.own_vp or self.window.fullscreen:
            return 0, 0
        cx, cy = self.centring()
        return -cx, -cy

    def output_logical(self):
        out = None
        if self.surface_output in self.outputs:
            out = self.outputs[self.surface_output]
        elif self.outputs:
            out = max(self.outputs.values(), key=lambda o: (o.get("mode") or (0, 0))[0] * (o.get("mode") or (0, 0))[1])
        if not out or not out.get("mode"):
            return None
        sc = max(1, out.get("scale", 1))
        return out["mode"][0] // sc, out["mode"][1] // sc

    def fit_zoom(self, avail_w, avail_h):
        if not self.res:
            return 1.0
        b, t = (fr.TOOLBAR_W, self.title_h) if (self.cfg.frame and not self.fullscreen) else (0, 0)
        vw, vh = self.view()
        z = min((avail_w - b) / vw, (avail_h - t) / vh)
        return max(ZOOM_MIN, min(ZOOM_MAX, z))

    def initial_zoom(self):
        if self.cfg.zoom not in (None, "", "auto"):
            return max(ZOOM_MIN, min(ZOOM_MAX, float(self.cfg.zoom) / 100.0))
        out = self.output_logical()
        if not out or not self.res:
            return 1.0
        return min(1.0, self.fit_zoom(out[0] - 2 * fr.BORDER, out[1] - PANEL_ALLOWANCE))

    def scaled_dest(self, sid, w, h):
        z = self.zoom or 1.0
        win = self.window
        if win and sid == win.surface:
            return self.area() or self.content_size()
        if self.turn & 1:
            w, h = h, w
        return max(1, int(math.ceil(w * z))), max(1, int(math.ceil(h * z)))

    def scaled_pos(self, x, y):
        z = self.zoom or 1.0
        cx, cy = self.content_offset()
        return int(round(x * z)) + cx, int(round(y * z)) + cy

    def geometry(self):
        w = self.window
        ox, oy = self.area_origin()
        if w and w.fullscreen and w.fs_size:
            return ox, oy, w.fs_size[0], w.fs_size[1]
        aw, ah = self.area() or self.content_size()
        b, t = self.frame_extent()
        return ox, oy - t, aw + b, ah + t

    def unscale_point(self, sid, x_fixed, y_fixed, pointer=False):
        """Compositor surface coords -> what the HWC expects (Android px at scale 1)."""
        z = self.zoom or 1.0
        x, y = P.fixed_to_float(x_fixed), P.fixed_to_float(y_fixed)
        if self.window and sid == self.window.surface:
            cx, cy = self.content_offset()
            x, y = x - cx, y - cy
            if self.res:
                dw, dh = self.content_size()
                x, y = min(max(x, 0.0), dw - 0.01), min(max(y, 0.0), dh - 0.01)
        x, y = x / z, y / z
        if self.turn and self.res and not (pointer and self.cfg.logical_pointer):
            # back to Android's natural orientation: its input reader turns touches itself
            # the focus or drag surface may be gone already (destroyed before its leave)
            size = None if self.window and sid == self.window.surface else \
                getattr(self.surfaces.get(sid), "req_dest", None)
            rw, rh = size or self.res     # HWC adds the layer's offset after receiving local input
            if self.turn & 1:
                rw, rh = rh, rw
            x, y = rotate(x, y, rw, rh, (4 - self.turn) % 4)
        return P.float_to_fixed(x), P.float_to_fixed(y)

    # -- applying geometry ----------------------------------------------------------------
    def _apply_messages(self, commit=True):
        """Messages that bring every tree surface and the frame up to date."""
        w = self.window
        if not w or not self.res or self.zoom is None:
            return []
        out = []
        S = self.surfaces.get(w.surface)
        if S is None:
            return []
        turning = bool(self.turn or self.shown_turn)
        self.shown_turn = self.turn
        if turning:
            out.extend(self._turn_messages(S))
        if S.viewport and S.req_dest:
            out.append(msg(S.viewport, P.WP_VIEWPORT_SET_DESTINATION, "ii", *self.scaled_dest(S.id, *S.req_dest)))
        elif not S.viewport and (w.own_vp or self._own_viewport()):
            out.append(msg(w.own_vp, P.WP_VIEWPORT_SET_DESTINATION, "ii", *self.content_size()))
        for cid in S.children:
            c = self.surfaces.get(cid)
            if not c or c.parent != S.id:
                continue
            if turning:
                out.extend(self._turn_messages(c))
            if c.sub and c.req_pos is not None:
                out.append(msg(c.sub, P.WL_SUBSURFACE_SET_POSITION, "ii", *self.scaled_pos(*self.turned_pos(c))))
            if c.viewport and c.req_dest:
                out.append(msg(c.viewport, P.WP_VIEWPORT_SET_DESTINATION, "ii", *self.scaled_dest(cid, *c.req_dest)))
            if commit and not c.dirty and (turning or (c.viewport and c.req_dest)):
                out.append(msg(cid, P.WL_SURFACE_COMMIT))
        if w.req_geometry is not None or w.committed:
            out.append(msg(w.xdg_surface, P.XDG_SURFACE_SET_WINDOW_GEOMETRY, "iiii", *self.geometry()))
        out.extend(self._frame_messages())
        if commit and not S.dirty:
            out.append(msg(S.id, P.WL_SURFACE_COMMIT))
        return out

    def _turn_messages(self, s):
        """The buffer transform (and viewport source) a tree surface needs for the current turn."""
        out = [msg(s.id, P.WL_SURFACE_SET_BUFFER_TRANSFORM, "i", self.turned_transform(s.req_transform))]
        if s.viewport and s.req_src:
            out.append(msg(s.viewport, P.WP_VIEWPORT_SET_SOURCE, "iiii", *self.turned_src(s.req_src)))
        return out

    def rotated(self):
        """Android turned its display (cfg.rotation): turn the picture and the window with it. A
        window the compositor sizes refits; a floating one keeps its zoom."""
        w = self.window
        if w and (w.fs_size or w.fill_size):
            self.zoom = self.fit_zoom(*(w.fs_size or w.fill_size))
        self.request_apply()

    def _own_viewport(self):
        """Android 11's HWC draws on its toplevel's surface and scales nothing: the zoom needs a
        viewport of ours there."""
        vpr = self._bind("wp_viewporter", 1)
        if vpr:
            self.window.own_vp = self.new_id("viewport")
            self.to_server(msg(vpr, P.WP_VIEWPORTER_GET_VIEWPORT, "no", self.window.own_vp, self.window.surface))
        return self.window.own_vp

    def apply_now(self):
        # Computed now, so the dirty flags reflect everything the HWC has sent
        for m in self._apply_messages():
            self.to_server(m)

    def set_zoom(self, z, report=True):
        if not self.res:
            return
        self.zoom = max(ZOOM_MIN, min(ZOOM_MAX, z))
        self.request_apply()
        if report:
            self._report_zoom()

    def _report_zoom(self):
        if self.zoom:
            self.emit("zoom {}".format(int(round(self.zoom * 100))))

    def _window_mapped(self):
        """First commit of the full-UI toplevel: create the frame."""
        if self.zoom is None:
            self.zoom = self.initial_zoom()
        if self.cfg.frame and self._can_frame():
            self._create_frame()
        self.request_apply()
        self.follow_display()

    FOLLOW_DELAY = 1.0

    def follow_display(self):
        """A match-display device: Android's display takes the mode of its window's monitor, and
        follows it (a Moonlight client setting the host's resolution, say). The HWC hotplugs its
        display at the size of any sized configure, so it gets one once a new mode has held for
        FOLLOW_DELAY, with the states it last had: hotplugs in quick succession crash Android 13's
        SurfaceFlinger. From then on the HWC ignores wl_output modes, so on several monitors it's
        the window's that counts. Not nested: Weston's output is our own window there.
        shortcut: a monitor turned to portrait still gives its landscape mode; swap the mode by
        its wl_output transform if users ask."""
        mode = self.display_mode()
        if not mode or mode == self.res:
            self.follow_due = None
        elif not self.follow_due or self.follow_due[1] != mode:
            self.follow_due = (time.monotonic() + self.FOLLOW_DELAY, mode)

    def display_mode(self):
        w = self.window
        if self.match and w and w.committed and not self.cfg.nested:
            return self.outputs.get(self.surface_output, {}).get("mode")
        return None

    def _follow_now(self):
        """follow_display's change, once due. True if messages were queued."""
        w, mode = self.window, self.display_mode()
        if not mode or mode == self.res:
            return False
        self.res = mode
        self.to_client(msg(w.toplevel, P.XDG_TOPLEVEL_EV_CONFIGURE, "iia", mode[0], mode[1], w.raw_states))
        # refit as for a new window, or to the size the compositor gives; never saved as the zoom
        if w.fs_size or w.fill_size:
            self.zoom = self.fit_zoom(*(w.fs_size or w.fill_size))
        else:
            self.zoom = self.initial_zoom()
        self.request_apply()
        return True
