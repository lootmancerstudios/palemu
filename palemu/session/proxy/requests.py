# SPDX-License-Identifier: GPL-3.0-or-later
"""Requests from the HWC on their way to the compositor.

The proxy follows the objects the HWC creates, so it knows each id's interface, and rewrites the
requests whose numbers are in Android's pixels (surfaces.py). Requests on objects of our own, the
touch we fake and the linux-dmabuf we serve, are answered here and never go upstream.

Handlers return None to pass a request on unchanged, [] to drop it, or the messages to send instead.
"""
import time
from typing import Optional

from .. import wlproto as P
from ..wlproto import Reader, msg
from .common import OWN_DMABUF_NAME, RECENT, TRACE, log_error, trace

TOUCH_RELEASE = 0           # wl_touch.release

SEAT_DEVICES = {
    P.WL_SEAT_GET_POINTER: "wl_pointer",
    P.WL_SEAT_GET_KEYBOARD: "wl_keyboard",
    P.WL_SEAT_GET_TOUCH: "wl_touch",
}

# Where each global's bind is noted, beyond the id's interface
BOUND = {
    "wl_seat": "seat",
    "wl_shm": "shm",
}


class RequestsMixin:
    """Routes each request by the interface of the object it is on."""

    def on_request(self, obj: int, op: int, payload: bytes) -> Optional[list]:
        RECENT.append((">>", self.objs.get(obj) or self.mine.get(obj), obj, op, len(payload)))
        try:
            res = self._on_request(obj, op, payload)
        except Exception:  # noqa: BLE001  fail open: forward the request as it came
            log_error("error handling request {}@{}.{}".format(self.objs.get(obj), obj, op))
            res = None
        if TRACE:
            trace(">>", obj, op, self.objs.get(obj) or self.mine.get(obj),
                  "" if res is None else "rewritten->{}".format(len(res)))
        return res

    def _on_request(self, obj: int, op: int, payload: bytes) -> Optional[list]:
        r = Reader(payload)
        if obj == 1:
            return self._display_request(op, r)
        iface = self.objs.get(obj)
        if iface is None:
            return None
        handler = REQUEST_HANDLERS.get(iface)
        if handler:
            return getattr(self, handler)(obj, op, r)
        if obj == self.own_touch:
            return self._own_touch_request(obj, op)
        if obj in self.own_dmabuf:
            return self._own_dmabuf_request(obj, iface, op, r)
        if self.cfg.cpu_buffers and iface in ("zwp_linux_dmabuf_v1", "zwp_linux_buffer_params_v1"):
            return self._dmabuf_request(obj, iface, op, r)
        return None

    def _display_request(self, op: int, r) -> None:
        if op == P.WL_DISPLAY_GET_REGISTRY:
            rid = r.n()
            self.objs[rid] = "wl_registry"
            self.registries.add(rid)
            if self.pending_outputs is None and self.serve_dmabuf():
                self.to_client(self.own_dmabuf_global(rid))
        elif op == P.WL_DISPLAY_SYNC and self.initial_sync is None and self.pending_outputs is not None:
            # the HWC's first roundtrip: the output globals wait for its end (events.py)
            self.initial_sync = r.n()
        return None

    # -- globals ------------------------------------------------------------------------------

    def _registry_request(self, obj: int, op: int, r) -> Optional[list]:
        if op != P.WL_REGISTRY_BIND:
            return None
        name, interface, version, new = r.u(), r.s(), r.u(), r.n()
        self.objs[new] = interface
        if name == OWN_DMABUF_NAME:
            return self._own_dmabuf_bind(new, version)
        if interface in BOUND:
            setattr(self, BOUND[interface], new)
        elif interface == "wl_data_device_manager":
            self.dnd_version = version
        elif interface == "wl_output":
            self.outputs.setdefault(new, {})
        elif interface == "wl_compositor":
            self.comp_version = version
        return None

    def _wm_base_request(self, obj: int, op: int, r) -> None:
        if op == P.XDG_WM_BASE_PONG:
            self._note_pong(r.u())
        elif op == P.XDG_WM_BASE_GET_XDG_SURFACE:
            new, sid = r.n(), r.o()
            self.objs[new] = "xdg_surface"
            self.xdg_surfaces[new] = sid
        return None

    def _note_pong(self, serial: int) -> None:
        """Ping latency, for the proxy's status dump (server.py)."""
        t0 = self.pings.pop(serial, None)
        if t0 is None:
            return
        latency = time.monotonic() - t0
        st = self.ping_stats
        st["pongs"] += 1
        st["last_latency"] = latency
        st["max_latency"] = max(st["max_latency"], latency)

    def _fractional_scale_manager_request(self, obj: int, op: int, r) -> None:
        if op == P.WP_FRACTIONAL_SCALE_MANAGER_GET:
            self.objs[r.n()] = "wp_fractional_scale_v1"
        return None

    # -- input devices ------------------------------------------------------------------------

    def _seat_request(self, obj: int, op: int, r) -> Optional[list]:
        kind = SEAT_DEVICES.get(op)
        if kind is None:
            return None
        new = r.n()
        self.objs[new] = kind
        setattr(self, kind[len("wl_"):], new)           # self.pointer, .keyboard, .touch
        if op == P.WL_SEAT_GET_TOUCH and self.fake_touch:
            # the compositor has no touch to give: this one is ours and never goes upstream
            self.own_touch = new
            if self.tr:
                self.tr.iface[new] = "wl_touch"
            return []
        return None

    def _own_touch_request(self, obj: int, op: int) -> list:
        if op == TOUCH_RELEASE:
            self.own_touch = self.touch = self.pinch = None
            self.objs.pop(obj, None)
            if self.tr:
                self.tr.iface.pop(obj, None)
            self.to_client(msg(1, P.WL_DISPLAY_EV_DELETE_ID, "u", obj))
        return []

    def _pointer_request(self, obj: int, op: int, r) -> Optional[list]:
        if op != P.WL_POINTER_SET_CURSOR:
            return None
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

    # -- clipboard and drag and drop ----------------------------------------------------------

    def _data_device_manager_request(self, obj: int, op: int, r) -> None:
        if op == P.WL_DATA_DEVICE_MANAGER_GET_DATA_DEVICE:
            did = r.n()
            self.objs[did] = "wl_data_device"
            self.data_device = (obj, did)
        elif op == P.WL_DATA_DEVICE_MANAGER_CREATE_DATA_SOURCE:
            sid = r.n()
            self.objs[sid] = "wl_data_source"
            self.source_types[sid] = []
        return None

    def _data_source_request(self, obj: int, op: int, r) -> None:
        if op == P.WL_DATA_SOURCE_OFFER and obj in self.source_types:
            self.source_types[obj].append(r.s())
        return None

    def _data_device_request(self, obj: int, op: int, r) -> Optional[list]:
        if op != P.WL_DATA_DEVICE_SET_SELECTION:
            return None
        if self.cfg.clipboard == "off":
            return []                     # Android's copies stay in Android
        self.own_source = r.o() or None
        if self.cfg.nested and self.own_source:
            self.fresh_copy = True
            self._copy_to_x11(self.own_source)
        return None

    def _data_offer_request(self, obj: int, op: int, r) -> Optional[list]:
        return self._offer_request(obj, op)


# interface -> the method that handles its requests
REQUEST_HANDLERS = {
    "wl_registry": "_registry_request",
    "wl_compositor": "_compositor_request",
    "wl_subcompositor": "_subcompositor_request",
    "wp_viewporter": "_viewporter_request",
    "xdg_wm_base": "_wm_base_request",
    "xdg_surface": "_xdg_surface_request",
    "xdg_toplevel": "_toplevel_request",
    "wl_pointer": "_pointer_request",
    "wl_seat": "_seat_request",
    "wp_fractional_scale_manager_v1": "_fractional_scale_manager_request",
    "wl_data_device_manager": "_data_device_manager_request",
    "wl_data_source": "_data_source_request",
    "wl_data_device": "_data_device_request",
    "wl_data_offer": "_data_offer_request",
    "wl_surface": "_surface_request",
    "wp_viewport": "_viewport_request",
    "wl_subsurface": "_subsurface_request",
}
