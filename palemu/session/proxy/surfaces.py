# SPDX-License-Identifier: GPL-3.0-or-later
"""The HWC's surfaces and windows, as its requests build and change them.

The HWC lays Android's display out in Android's pixels, upright. Its requests on the window's
surface tree are rewritten to the zoomed, turned picture the desktop shows (geometry.py), and the
full-UI window is noted when the HWC makes it so the frame can go around it.
"""
from typing import Optional

from .. import wlproto as P
from ..wlproto import msg
from .common import FULL_DAMAGE, FULL_UI_APP_ID, GRIP_KINDS
from .model import Surf, Window

APP_ID_PREFIX = "waydroid."            # the HWC names app windows waydroid.<package>


def is_full_ui(app_id: Optional[str]) -> bool:
    return app_id in (None, FULL_UI_APP_ID)


class SurfacesMixin:
    """Follows the surface tree and rewrites what it says in Android's pixels."""

    # -- making objects -----------------------------------------------------------------------

    def _compositor_request(self, obj: int, op: int, r) -> None:
        if op == P.WL_COMPOSITOR_CREATE_SURFACE:
            sid = r.n()
            self.objs[sid] = "wl_surface"
            self.surfaces[sid] = Surf(sid)
        return None

    def _subcompositor_request(self, obj: int, op: int, r) -> Optional[list]:
        if op != P.WL_SUBCOMPOSITOR_GET_SUBSURFACE:
            return None
        new, sid, parent = r.n(), r.o(), r.o()
        self.objs[new] = "wl_subsurface"
        self.subsurfaces[new] = sid
        s = self.surfaces.get(sid)
        if s:
            s.parent, s.sub = parent, new
            if parent in self.surfaces:
                self.surfaces[parent].children.append(sid)
        w = self.window
        if w and w.frame and parent == w.surface:
            # a new HWC layer (the on-screen keyboard, a dialog) would cover the toolbar's tooltip, our
            # inside-edge grips, voice typing's pill and the controls' overlay: each is put right above
            # the layer, so the last placed ends lowest
            return [msg(obj, op, "noo", new, sid, parent)] + [
                msg(w.frame[kind + "_sub"], P.WL_SUBSURFACE_PLACE_ABOVE, "o", sid)
                for kind in ("toolbar",) + GRIP_KINDS + ("voice", "overlay") if kind + "_sub" in w.frame]
        return None

    def _viewporter_request(self, obj: int, op: int, r) -> Optional[list]:
        if op != P.WP_VIEWPORTER_GET_VIEWPORT:
            return None
        new, sid = r.n(), r.o()
        self.objs[new] = "wp_viewport"
        self.viewports[new] = sid
        if sid in self.surfaces:
            self.surfaces[sid].viewport = new
        w = self.window
        if w and w.own_vp and sid == w.surface:
            # a surface has one viewport: ours makes way for the HWC's
            own, w.own_vp = w.own_vp, None
            return [msg(own, P.WP_VIEWPORT_DESTROY), msg(obj, op, "no", new, sid)]
        return None

    # -- wl_surface ---------------------------------------------------------------------------

    def _surface_request(self, sid: int, op: int, r) -> Optional[list]:
        s = self.surfaces.get(sid)
        if s is None:
            return None
        if op == P.WL_SURFACE_ATTACH:
            buf = r.o()
            s.fresh = bool(buf)
            copy = self.copies.get(buf)
            if copy:
                self.cfg.gpu.read(*copy)  # the frame Android drew, into the memory the compositor reads
        on_android = self.in_tree(sid)
        if op == P.WL_SURFACE_SET_BUFFER_TRANSFORM:
            s.req_transform = r.i()
            if on_android or sid == self.cursor_surface:
                s.dirty = True
                return [msg(sid, op, "i", self.turned_transform(s.req_transform))]
            return None
        if op == P.WL_SURFACE_DESTROY:
            self._forget_surface(sid)
            return None
        if op == P.WL_SURFACE_COMMIT:
            return self._commit(sid, s)
        if not on_android:
            return None
        s.dirty = True
        if op == P.WL_SURFACE_DAMAGE and (self.zoom not in (None, 1.0) or self.turn):
            # damage is in Android's pixels: past a zoom or turn, the whole surface is marked
            return [msg(sid, P.WL_SURFACE_DAMAGE, "iiii", 0, 0, FULL_DAMAGE, FULL_DAMAGE)]
        if op == P.WL_SURFACE_SET_OPAQUE_REGION:
            return []                     # in Android's pixels too, and only an optimisation
        return None

    def _commit(self, sid: int, s: Surf) -> list:
        s.dirty = False
        if s.fresh:
            s.fresh = False
            if self.in_tree(sid):
                self.fps_frame()
        w = self.window
        if w and sid == w.surface and not w.committed:
            w.committed = True
            self._window_mapped()
        return [msg(sid, P.WL_SURFACE_COMMIT)]

    # -- wp_viewport --------------------------------------------------------------------------

    def _viewport_request(self, vid: int, op: int, r) -> Optional[list]:
        sid = self.viewports.get(vid)
        if op == P.WP_VIEWPORT_DESTROY:
            self._viewport_gone(vid, sid)
            return None
        if op == P.WP_VIEWPORT_SET_SOURCE and sid in self.surfaces:
            # kept for any surface: one joining the tree later must not turn under an old crop
            self.surfaces[sid].req_src = (r.i(), r.i(), r.i(), r.i())
        if sid in self.surfaces and sid == self.cursor_surface:
            return self._cursor_viewport_request(vid, op, r)
        if not self.in_tree(sid):
            return None
        s = self.surfaces[sid]
        s.dirty = True
        if op == P.WP_VIEWPORT_SET_SOURCE:
            return [msg(vid, op, "iiii", *self.turned_src(s.req_src))]
        if op == P.WP_VIEWPORT_SET_DESTINATION:
            return self._set_destination(vid, sid, s, r.i(), r.i())
        return None

    def _viewport_gone(self, vid: int, sid: Optional[int]) -> None:
        self.viewports.pop(vid, None)
        s = self.surfaces.get(sid)
        if s and s.viewport == vid:
            s.viewport = None
            s.req_src = None

    def _set_destination(self, vid: int, sid: int, s: Surf, width: int, height: int) -> Optional[list]:
        if width <= 0 or height <= 0:
            s.req_dest = None
            return None
        s.req_dest = (width, height)
        if self.res is None and self.window and sid == self.window.surface:
            self.res = (width, height)    # the HWC works at scale 1: this is Android's display
        if self.zoom is None:
            self.zoom = self.initial_zoom()
        dw, dh = self.scaled_dest(sid, width, height)
        return [msg(vid, P.WP_VIEWPORT_SET_DESTINATION, "ii", dw, dh)]

    def _cursor_viewport_request(self, vid: int, op: int, r) -> Optional[list]:
        """Android's pointer is drawn turned with its display, like the picture: turn it back. It is
        drawn in Android's pixels too: the window's zoom scales it as it scales the picture, or it
        shows at Android's density over a smaller picture (twice the desktop's cursor)."""
        if op == P.WP_VIEWPORT_SET_SOURCE:
            return [msg(vid, op, "iiii", *self.turned_src(self.surfaces[self.cursor_surface].req_src))]
        if op == P.WP_VIEWPORT_SET_DESTINATION:
            w, h = r.i(), r.i()
            if w <= 0 or h <= 0:
                return None
            if self.turn & 1:
                w, h = h, w
            z = self.zoom or 1.0
            return [msg(vid, op, "ii", max(1, round(w * z)), max(1, round(h * z)))]
        return None

    # -- wl_subsurface ------------------------------------------------------------------------

    def _subsurface_request(self, subid: int, op: int, r) -> Optional[list]:
        sid = self.subsurfaces.get(subid)
        if op == P.WL_SUBSURFACE_DESTROY:
            self._subsurface_gone(subid, sid)
            return None
        if op != P.WL_SUBSURFACE_SET_POSITION or not self.window or sid is None:
            return None
        s = self.surfaces.get(sid)
        if not s or s.parent != self.window.surface:
            return None
        s.req_pos = (r.i(), r.i())
        self.surfaces[self.window.surface].dirty = True
        px, py = self.scaled_pos(*self.turned_pos(s))
        return [msg(subid, P.WL_SUBSURFACE_SET_POSITION, "ii", px, py)]

    def _subsurface_gone(self, subid: int, sid: Optional[int]) -> None:
        """The surface loses its role: no stale set_position for it, and no second entry among its
        parent's children when the HWC makes it a subsurface again."""
        self.subsurfaces.pop(subid, None)
        s = self.surfaces.get(sid)
        if not s or s.sub != subid:
            return
        parent = self.surfaces.get(s.parent)
        if parent and sid in parent.children:
            parent.children.remove(sid)
        s.parent = s.sub = None

    # -- xdg_surface and xdg_toplevel ---------------------------------------------------------

    def _xdg_surface_request(self, xid: int, op: int, r) -> Optional[list]:
        if op == P.XDG_SURFACE_GET_TOPLEVEL:
            new = r.n()
            self.objs[new] = "xdg_toplevel"
            self.toplevels[new] = {"xdg": xid, "surface": self.xdg_surfaces.get(xid), "app_id": None}
            return None
        w = self.window
        if not w or xid != w.xdg_surface:
            return None
        if op == P.XDG_SURFACE_SET_WINDOW_GEOMETRY:
            w.req_geometry = (r.i(), r.i(), r.i(), r.i())
            self.surfaces[w.surface].dirty = True
            if self.res is None:
                self.res = (w.req_geometry[2], w.req_geometry[3])
            return [msg(xid, op, "iiii", *self.geometry())]
        if op == P.XDG_SURFACE_ACK_CONFIGURE and w.pending_apply:
            # the HWC has taken the configure in: now the new layout can follow it
            w.pending_apply = False
            self.request_apply()
        elif op == P.XDG_SURFACE_DESTROY:
            self._drop_window()
        return None

    def _toplevel_request(self, tid: int, op: int, r) -> Optional[list]:
        t = self.toplevels.get(tid)
        if t is None:
            return None
        if op == P.XDG_TOPLEVEL_SET_TITLE:
            return [msg(tid, op, "s", self.title_for(r.s()))]
        if op == P.XDG_TOPLEVEL_SET_APP_ID:
            return self._set_app_id(tid, t, r.s())
        if op in (P.XDG_TOPLEVEL_SET_MAXIMIZED, P.XDG_TOPLEVEL_UNSET_MAXIMIZED) and is_full_ui(t["app_id"]):
            # The HWC's calibration maximize would skew the zoom; the window size is ours. It
            # comes before set_app_id, so a toplevel not yet known as an app's counts as full-UI.
            return []
        if op == P.XDG_TOPLEVEL_DESTROY:
            return self._toplevel_gone(tid)
        return None

    def _set_app_id(self, tid: int, t: dict, app_id: Optional[str]) -> list:
        """The app id tells the full-UI window from an app's: the first full-UI one is the window
        the frame goes around."""
        t["app_id"] = app_id
        if is_full_ui(app_id) and self.window is None and t["surface"] in self.surfaces:
            self.window = Window(tid, t["xdg"], t["surface"])
            if self.zoom is None and self.res:
                self.zoom = self.initial_zoom()
        return [msg(tid, P.XDG_TOPLEVEL_SET_APP_ID, "s", self.app_id_for(app_id))]

    def _toplevel_gone(self, tid: int) -> Optional[list]:
        out = None
        if self.window and self.window.toplevel == tid:
            out = [msg(tid, P.XDG_TOPLEVEL_DESTROY)]
            self._drop_window()
        del self.toplevels[tid]
        return out

    # -- labels -------------------------------------------------------------------------------

    def title_for(self, title: Optional[str]) -> str:
        if not title or title == FULL_UI_APP_ID:
            return "Palemu · {}".format(self.cfg.name)
        return "{} · {}".format(title, self.cfg.name)

    def app_id_for(self, app_id: Optional[str]) -> str:
        """One app id per device and app, so the desktop groups and pins each apart."""
        base = "palemu.{}".format(self.cfg.id)
        if not app_id or app_id == FULL_UI_APP_ID:
            return base
        if app_id.startswith(APP_ID_PREFIX):
            return base + "." + app_id[len(APP_ID_PREFIX):]
        return base + "." + app_id
