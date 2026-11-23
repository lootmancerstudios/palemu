# SPDX-License-Identifier: GPL-3.0-or-later
import time
from .. import wlproto as P
from ..wlproto import Reader
from ..wlproto import msg
from .common import FULL_DAMAGE, FULL_UI_APP_ID, GRIP_KINDS, OWN_DMABUF_NAME, RECENT, TRACE, log_error, trace
from .model import Surf, Window


class RequestsMixin:
    """Requests from the HWC on their way to the compositor, rewritten where needed."""

    # -- client -> server -------------------------------------------------------------
    def on_request(self, obj, op, payload):
        RECENT.append((">>", self.objs.get(obj) or self.mine.get(obj), obj, op, len(payload)))
        try:
            res = self._on_request(obj, op, payload)
        except Exception:  # noqa: BLE001  fail open: forward the request unchanged
            log_error("error handling request {}@{}.{}".format(self.objs.get(obj), obj, op))
            res = None
        if TRACE:
            trace(">>", obj, op, self.objs.get(obj) or self.mine.get(obj),
                  "" if res is None else "rewritten->{}".format(len(res)))
        return res

    def _on_request(self, obj, op, payload):
        iface = self.objs.get(obj)
        r = Reader(payload)
        if obj == 1:
            if op == P.WL_DISPLAY_GET_REGISTRY:
                rid = r.n()
                self.objs[rid] = "wl_registry"
                self.registries.add(rid)
                if self.pending_outputs is None and self.serve_dmabuf():
                    self.to_client(self.own_dmabuf_global(rid))
            elif op == P.WL_DISPLAY_SYNC and self.initial_sync is None and self.pending_outputs is not None:
                self.initial_sync = r.n()
            return None
        if iface is None:
            return None
        if iface == "wl_registry" and op == P.WL_REGISTRY_BIND:
            name = r.u()
            name_iface = r.s()
            version = r.u()
            new = r.n()
            self.objs[new] = name_iface
            if name == OWN_DMABUF_NAME:
                return self._own_dmabuf_bind(new, version)
            if name_iface == "wl_data_device_manager":
                self.dnd_version = version
            elif name_iface == "wl_seat":
                self.seat = new
            elif name_iface == "wl_output":
                self.outputs.setdefault(new, {})
            elif name_iface == "wl_shm":
                self.shm = new
            elif name_iface == "wl_compositor":
                self.comp_version = version
            return None
        if iface == "wl_compositor" and op == P.WL_COMPOSITOR_CREATE_SURFACE:
            sid = r.n()
            self.objs[sid] = "wl_surface"
            self.surfaces[sid] = Surf(sid)
            return None
        if iface == "wl_subcompositor" and op == P.WL_SUBCOMPOSITOR_GET_SUBSURFACE:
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
                # New HWC layers would cover the toolbar's tooltip and our inside-edge grips.
                return [msg(obj, op, "noo", new, sid, parent)] + [
                    msg(w.frame[kind + "_sub"], P.WL_SUBSURFACE_PLACE_ABOVE, "o", sid)
                    for kind in ("toolbar",) + GRIP_KINDS]
            return None
        if iface == "wp_viewporter" and op == P.WP_VIEWPORTER_GET_VIEWPORT:
            new, sid = r.n(), r.o()
            self.objs[new] = "wp_viewport"
            self.viewports[new] = sid
            if sid in self.surfaces:
                self.surfaces[sid].viewport = new
            w = self.window
            if w and w.own_vp and sid == w.surface:     # a surface has one viewport: ours goes
                own, w.own_vp = w.own_vp, None
                return [msg(own, P.WP_VIEWPORT_DESTROY), msg(obj, op, "no", new, sid)]
            return None
        if iface == "xdg_wm_base" and op == 3:          # pong
            t0 = self.pings.pop(r.u(), None)
            if t0 is not None:
                lat = time.monotonic() - t0
                st = self.ping_stats
                st["pongs"] += 1
                st["last_latency"] = lat
                st["max_latency"] = max(st["max_latency"], lat)
            return None
        if iface == "xdg_wm_base" and op == P.XDG_WM_BASE_GET_XDG_SURFACE:
            new, sid = r.n(), r.o()
            self.objs[new] = "xdg_surface"
            self.xdg_surfaces[new] = sid
            return None
        if iface == "xdg_surface":
            return self._xdg_surface_request(obj, op, r)
        if iface == "xdg_toplevel":
            return self._toplevel_request(obj, op, r, payload)
        if iface == "wl_pointer" and op == P.WL_POINTER_SET_CURSOR:
            serial = r.u()
            self.cursor_surface = r.o() or None
            hx, hy = r.i(), r.i()
            if not self.cursor_surface:
                return None
            if self.my_globals.get("wp_cursor_shape_manager_v1"):
                # The desktop's own arrow: Android's image is drawn at Android's density, twice the
                # desktop's cursor over a picture shown at half size, and compositors size cursor
                # images differently (Hyprland ignores a cursor's viewport)
                self._set_cursor("default", serial)
                return []
            # the hotspot is in the cursor's own pixels, which the window's zoom scales (cursor_size)
            z = self.zoom or 1.0
            return [msg(obj, op, "uoii", serial, self.cursor_surface, round(hx * z), round(hy * z))]
        if iface == "wl_seat":
            if op in (P.WL_SEAT_GET_POINTER, P.WL_SEAT_GET_KEYBOARD, P.WL_SEAT_GET_TOUCH):
                new = r.n()
                kind = {P.WL_SEAT_GET_POINTER: "wl_pointer", P.WL_SEAT_GET_KEYBOARD: "wl_keyboard",
                        P.WL_SEAT_GET_TOUCH: "wl_touch"}[op]
                self.objs[new] = kind
                setattr(self, kind[3:], new)
                if op == P.WL_SEAT_GET_TOUCH and self.fake_touch:
                    # the compositor has no touch to give: this one is ours, it never goes upstream
                    self.own_touch = new
                    if self.tr:
                        self.tr.iface[new] = "wl_touch"
                    return []
            return None
        if obj == self.own_touch and obj is not None:
            if op == 0:                                     # release
                self.own_touch = self.touch = self.pinch = None
                self.objs.pop(obj, None)
                if self.tr:
                    self.tr.iface.pop(obj, None)
                self.to_client(msg(1, P.WL_DISPLAY_EV_DELETE_ID, "u", obj))
            return []
        if iface == "wp_fractional_scale_manager_v1" and op == P.WP_FRACTIONAL_SCALE_MANAGER_GET:
            self.objs[r.n()] = "wp_fractional_scale_v1"
            return None
        if iface == "wl_data_device_manager":
            if op == P.WL_DATA_DEVICE_MANAGER_GET_DATA_DEVICE:
                did = r.n()
                self.objs[did] = "wl_data_device"
                self.data_device = (obj, did)
            elif op == P.WL_DATA_DEVICE_MANAGER_CREATE_DATA_SOURCE:
                sid = r.n()
                self.objs[sid] = "wl_data_source"
                self.source_types[sid] = []
            return None
        if iface == "wl_data_source" and op == P.WL_DATA_SOURCE_OFFER and obj in self.source_types:
            self.source_types[obj].append(r.s())
            return None
        if iface == "wl_data_device" and op == P.WL_DATA_DEVICE_SET_SELECTION:
            if self.cfg.clipboard == "off":
                return []                   # nor Android's the host
            self.own_source = r.o() or None
            if self.cfg.nested and self.own_source:
                self.fresh_copy = True
                self._copy_to_x11(self.own_source)
            return None
        if iface == "wl_data_offer":
            return self._offer_request(obj, op)
        if iface == "wl_surface":
            return self._surface_request(obj, op, r)
        if iface == "wp_viewport":
            return self._viewport_request(obj, op, r)
        if iface == "wl_subsurface":
            return self._subsurface_request(obj, op, r)
        if obj in self.own_dmabuf:
            return self._own_dmabuf_request(obj, iface, op, r)
        if self.cfg.cpu_buffers and iface in ("zwp_linux_dmabuf_v1", "zwp_linux_buffer_params_v1"):
            return self._dmabuf_request(obj, iface, op, r)
        return None

    def _surface_request(self, sid, op, r):
        s = self.surfaces.get(sid)
        if s is None:
            return None
        if op == P.WL_SURFACE_ATTACH:
            copy = self.copies.get(r.o())
            if copy:
                self.cfg.gpu.read(*copy)    # the frame Android drew, into the memory the compositor reads
        tree = self.in_tree(sid)
        if op == P.WL_SURFACE_SET_BUFFER_TRANSFORM:
            s.req_transform = r.i()
            if tree or sid == self.cursor_surface:
                s.dirty = True
                return [msg(sid, op, "i", self.turned_transform(s.req_transform))]
            return None
        if op == P.WL_SURFACE_DESTROY:
            self._forget_surface(sid)
            return None
        if op == P.WL_SURFACE_COMMIT:
            out = []
            s.dirty = False
            out.append(msg(sid, P.WL_SURFACE_COMMIT))
            w = self.window
            if w and sid == w.surface and not w.committed:
                w.committed = True
                self._window_mapped()
            return out
        if not tree:
            return None
        s.dirty = True
        if op == P.WL_SURFACE_DAMAGE and (self.zoom not in (None, 1.0) or self.turn):
            return [msg(sid, P.WL_SURFACE_DAMAGE, "iiii", 0, 0, FULL_DAMAGE, FULL_DAMAGE)]
        if op == P.WL_SURFACE_SET_OPAQUE_REGION:
            return []   # coordinates would need scaling; it is only an optimisation
        return None

    def _viewport_request(self, vid, op, r):
        sid = self.viewports.get(vid)
        if op == P.WP_VIEWPORT_DESTROY:
            self.viewports.pop(vid, None)
            if sid in self.surfaces and self.surfaces[sid].viewport == vid:
                self.surfaces[sid].viewport = None
                self.surfaces[sid].req_src = None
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
            w, h = r.i(), r.i()
            if w <= 0 or h <= 0:
                s.req_dest = None
                return None
            s.req_dest = (w, h)
            if self.res is None and self.window and sid == self.window.surface:
                self.res = (w, h)       # HWC scale is 1, so this is the Android size
            if self.zoom is None:
                self.zoom = self.initial_zoom()
            dw, dh = self.scaled_dest(sid, w, h)
            return [msg(vid, P.WP_VIEWPORT_SET_DESTINATION, "ii", dw, dh)]
        return None

    def _cursor_viewport_request(self, vid, op, r):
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

    def _subsurface_request(self, subid, op, r):
        sid = self.subsurfaces.get(subid)
        if op == P.WL_SUBSURFACE_DESTROY:
            self.subsurfaces.pop(subid, None)
            # The surface loses its role: no stale set_position for it, no duplicate child when
            # the HWC makes it a subsurface again
            s = self.surfaces.get(sid)
            if s and s.sub == subid:
                parent = self.surfaces.get(s.parent)
                if parent and sid in parent.children:
                    parent.children.remove(sid)
                s.parent = s.sub = None
            return None
        if op != P.WL_SUBSURFACE_SET_POSITION or not self.window or sid is None:
            return None
        s = self.surfaces.get(sid)
        if not s or s.parent != self.window.surface:
            return None
        x, y = r.i(), r.i()
        s.req_pos = (x, y)
        self.surfaces[self.window.surface].dirty = True
        px, py = self.scaled_pos(*self.turned_pos(s))
        return [msg(subid, P.WL_SUBSURFACE_SET_POSITION, "ii", px, py)]

    def _xdg_surface_request(self, xid, op, r):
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
            return [msg(xid, P.XDG_SURFACE_SET_WINDOW_GEOMETRY, "iiii", *self.geometry())]
        if op == P.XDG_SURFACE_ACK_CONFIGURE and w.pending_apply:
            # Apply the new geometry right after the HWC has acked the configure
            w.pending_apply = False
            self.request_apply()
            return None
        if op == P.XDG_SURFACE_DESTROY:
            self._drop_window()
        return None

    def _toplevel_request(self, tid, op, r, payload):
        t = self.toplevels.get(tid)
        if t is None:
            return None
        if op == P.XDG_TOPLEVEL_SET_TITLE:
            title = r.s()
            return [msg(tid, op, "s", self.title_for(title))]
        if op == P.XDG_TOPLEVEL_SET_APP_ID:
            app_id = r.s()
            t["app_id"] = app_id
            if app_id in (None, FULL_UI_APP_ID) and self.window is None and t["surface"] in self.surfaces:
                self.window = Window(tid, t["xdg"], t["surface"])
                if self.zoom is None and self.res:
                    self.zoom = self.initial_zoom()
            return [msg(tid, op, "s", self.app_id_for(app_id))]
        if op in (P.XDG_TOPLEVEL_SET_MAXIMIZED, P.XDG_TOPLEVEL_UNSET_MAXIMIZED) and \
                self.toplevels.get(tid, {}).get("app_id") in (None, FULL_UI_APP_ID):
            # The HWC's calibration maximize would skew the zoom; the window size is ours. It
            # comes before set_app_id, so a toplevel not yet known as an app's counts as full-UI.
            return []
        if op == P.XDG_TOPLEVEL_DESTROY:
            if self.window and self.window.toplevel == tid:
                out = [msg(tid, op)]
                self._drop_window()
                del self.toplevels[tid]
                return out
            del self.toplevels[tid]
        return None

    # -- labels -------------------------------------------------------------------------
    def title_for(self, title):
        if not title or title == FULL_UI_APP_ID:
            return "Palemu · {}".format(self.cfg.name)
        return "{} · {}".format(title, self.cfg.name)

    def app_id_for(self, app_id):
        base = "palemu.{}".format(self.cfg.id)
        if not app_id or app_id == FULL_UI_APP_ID:
            return base
        if app_id.startswith("waydroid."):
            return base + "." + app_id[len("waydroid."):]
        return base + "." + app_id
