# SPDX-License-Identifier: GPL-3.0-or-later
import struct
import sys
from .. import wlproto as P
from ..wlproto import ProtocolError
from ..wlproto import Reader
from ..wlproto import msg
from .common import RECENT, TRACE, build_message, log_error, trace


class EventsMixin:
    """Events from the compositor on their way to the HWC."""

    # -- server -> client ---------------------------------------------------------------
    def on_event(self, obj, op, payload):
        if obj == 1 and op == P.WL_DISPLAY_EV_ERROR:
            self.protocol_error = True
            try:
                r = Reader(payload)
                bad, code, text = r.o(), r.u(), r.s()
                sys.stderr.write("wayland protocol error on object {} ({}): code {}: {}\n".format(
                    bad, self.objs.get(bad) or self.mine.get(bad), code, text))
            except ProtocolError:
                pass
        RECENT.append(("<<", self.objs.get(obj) or self.mine.get(obj), obj, op, len(payload)))
        try:
            res = self._on_event(obj, op, payload)
        except Exception:  # noqa: BLE001  fail open: forward the event unchanged
            log_error("error handling event {}@{}.{}".format(self.objs.get(obj), obj, op))
            res = [] if obj in self.mine else None
        if TRACE:
            trace("<<", obj, op, self.objs.get(obj) or self.mine.get(obj),
                  "" if res is None else "rewritten->{}".format(len(res)))
        return res

    def _on_event(self, obj, op, payload):
        if obj in self.mine:
            self._own_object_event(obj, op, payload)
            return []
        if obj == self.initial_sync and op == P.WL_CALLBACK_EV_DONE:
            pending, self.pending_outputs = self.pending_outputs, None
            self.initial_sync = None
            if self.serve_dmabuf():
                pending = [self.own_dmabuf_global(rid) for rid in self.registries] + pending
            return pending + [build_message(obj, op, payload)] if pending else None
        iface = self.objs.get(obj)
        r = Reader(payload)
        if obj == 1:
            if op == P.WL_DISPLAY_EV_DELETE_ID:
                dead = r.u()
                if dead in self.mine:
                    del self.mine[dead]
                    return []
                self._forget(dead)
            return None
        if iface is None:
            return None
        if iface == "wl_registry":
            if op == P.WL_REGISTRY_EV_GLOBAL:
                name = r.u()
                gi = r.s()
                ver = r.u()
                self.globals[name] = (gi, ver)
                if gi == "wl_output" and self.pending_outputs is not None:
                    # Let the HWC's output roundtrip drain dmabuf modifiers before starting its dispatch thread.
                    self.pending_outputs.append(build_message(obj, op, payload))
                    return []
            elif op == P.WL_REGISTRY_EV_GLOBAL_REMOVE:
                self.globals.pop(r.u(), None)
                if self.pending_outputs is not None:
                    self.pending_outputs.append(build_message(obj, op, payload))
                    return []
            return None
        if iface == "wl_shm" and op == P.WL_SHM_EV_FORMAT:
            self.shm_formats.add(r.u())
            return None
        if iface == "wl_output":
            out = self.outputs.setdefault(obj, {})
            if op == P.WL_OUTPUT_EV_SCALE:
                out["scale"] = r.i()
                return [msg(obj, op, "i", 1)]          # the HWC always works at scale 1
            if op == P.WL_OUTPUT_EV_MODE:
                flags, w, h = r.u(), r.i(), r.i()
                if flags & 1:
                    out["mode"] = (w, h)
            elif op == P.WL_OUTPUT_EV_DONE and obj == self.surface_output:
                self.follow_display()       # once per change: done ends a burst of output events
            return None
        if iface == "wp_fractional_scale_v1" and op == P.WP_FRACTIONAL_SCALE_EV_PREFERRED:
            return [msg(obj, op, "u", 120)]
        if iface == "wl_surface" and op == 0 and self.window and obj == self.window.surface:
            self.surface_output = r.o()             # wl_surface.enter(output)
            self.follow_display()
            return None
        if iface == "xdg_wm_base" and op == 0:          # ping
            # Answered here: the compositor asks whether the window's client is alive, and that is
            # us. Android can't answer while it is frozen (idle_action, close_action) or while the
            # HWC's one thread waits on something, and the desktop would offer to kill the window.
            self.ping_stats["pings"] += 1
            self.ping_stats["pongs"] += 1
            self.to_server(msg(obj, P.XDG_WM_BASE_PONG, "u", r.u()))
            return []
        if iface == "xdg_toplevel":
            return self._toplevel_event(obj, op, r)
        if iface == "wl_seat" and op == 0:                  # capabilities
            caps = r.u()
            if self.cfg.wheel_zoom != "off" and not caps & P.WL_SEAT_CAPABILITY_TOUCH:
                # pinching needs a touchscreen in Android: offer the HWC one (Session.pinch_by)
                self.fake_touch = True
                return [msg(obj, op, "u", caps | P.WL_SEAT_CAPABILITY_TOUCH)]
            return None
        if iface == "wl_pointer":
            return self._pointer_event(obj, op, r, payload)
        if iface == "wl_touch":
            return self._touch_event(obj, op, r, payload)
        if iface == "wl_keyboard":
            return self._keyboard_event(obj, op, r)
        if iface == "wl_data_device":
            return self._data_device_event(obj, op, r, payload)
        if iface == "wl_data_offer" and op == P.WL_DATA_OFFER_EV_OFFER and obj in self.offers:
            self.offers[obj].append(r.s())
            return None
        if iface == "wl_data_offer" and op == P.WL_DATA_OFFER_EV_ACTION and obj == self.file_drag:
            self.drag_action = r.u()
            return []
        if iface == "wl_data_source" and op == P.WL_DATA_SOURCE_EV_CANCELLED and obj == self.own_source:
            self.own_source = None
        return None

    def _toplevel_event(self, tid, op, r):
        w = self.window
        if not w or tid != w.toplevel:
            if op == P.XDG_TOPLEVEL_EV_CONFIGURE and tid in self.toplevels:
                return self._app_configure(self.toplevels[tid], tid, op, r)
            return None
        if op == P.XDG_TOPLEVEL_EV_CLOSE:
            self._close_requested()
            return []          # the HWC would wipe all Android recent tasks
        if op != P.XDG_TOPLEVEL_EV_CONFIGURE:
            return None
        width, height = r.i(), r.i()
        raw_states = r.a()
        states = set(struct.unpack("={}I".format(len(raw_states) // 4), raw_states))
        self._configure(width, height, states)
        w.raw_states = raw_states
        # The HWC would hotplug Android's display on any real size: hide it
        return [msg(tid, op, "iia", 0, 0, raw_states)]

    @staticmethod
    def _app_configure(t, tid, op, r):
        """An app window: the HWC hotplugs Android's display (new buffers, touch reset, a
        visible stall) on every sized configure, and the desktop sends one on each focus
        change. Only a new size gets through, so resizing still works."""
        width, height, raw_states = r.i(), r.i(), r.a()
        if (width, height) == t.get("size"):
            width = height = 0
        elif width > 1 and height > 1:
            t["size"] = (width, height)
        return [msg(tid, op, "iia", width, height, raw_states)]

    FILL_STATES = {P.XDG_TOPLEVEL_STATE_MAXIMIZED, 5, 6, 7, 8}     # maximized, tiled_*

    def _configure(self, width, height, states):
        w = self.window
        if self.cfg.nested and P.XDG_TOPLEVEL_STATE_FULLSCREEN in states:
            states = (states - {P.XDG_TOPLEVEL_STATE_FULLSCREEN}) | {P.XDG_TOPLEVEL_STATE_MAXIMIZED}
        was_fs, was_fill, was_resizing = w.fullscreen, w.fill_size is not None, w.resizing
        w.fullscreen = P.XDG_TOPLEVEL_STATE_FULLSCREEN in states
        w.maximized = P.XDG_TOPLEVEL_STATE_MAXIMIZED in states
        filling = bool(states & self.FILL_STATES) and not w.fullscreen
        w.resizing = P.XDG_TOPLEVEL_STATE_RESIZING in states
        sized = width > 0 and height > 0
        changed = False
        if w.fullscreen:
            if sized:
                if not was_fs and not was_fill:
                    w.saved_zoom = self.zoom
                w.fs_size, w.fill_size = (width, height), None
                self.zoom = self.fit_zoom(width, height)
                changed = True
        elif filling:
            if sized:
                if not was_fs and not was_fill:
                    w.saved_zoom = self.zoom
                w.fill_size, w.fs_size = (width, height), None
                self.zoom = self.fit_zoom(width, height)
                changed = True
        elif was_fs or was_fill:
            # back to a normal window: restore the zoom it had before
            self.zoom = w.saved_zoom or self.zoom
            w.fs_size = w.fill_size = None
            changed = True
        elif sized and self.res:
            gx, gy, gw, gh = self.geometry()
            if w.resizing or abs(width - gw) > 1 or abs(height - gh) > 1:
                # Keep the first changed axis through the final configure: compositors can leave
                # the undragged side fixed while our aspect-preserving geometry changes both.
                axis = w.resize_axis
                if axis is None:
                    axis = 0 if abs(width - gw) >= abs(height - gh) else 1
                    if w.resizing and (width, height) != (gw, gh):
                        w.resize_axis = axis
                far = 1 << 30
                self.zoom = self.fit_zoom(width, far) if axis == 0 else \
                    self.fit_zoom(far, height)
                changed = True
        if not w.resizing:
            w.resize_axis = None
        if was_resizing and not w.resizing:
            self._report_zoom()
        if changed or was_fs != w.fullscreen:
            w.pending_apply = True
