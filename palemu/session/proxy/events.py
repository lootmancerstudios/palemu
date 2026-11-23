# SPDX-License-Identifier: GPL-3.0-or-later
"""Events from the compositor on their way to the HWC.

Most pass through untouched. Some are rewritten so the HWC keeps seeing the Android display it
expects (scale 1, no hotplugs from window sizes); some are answered here (pings); and events for
our own objects never reach the HWC at all.

Handlers return None to pass an event on unchanged, [] to drop it, or the messages to send instead.
"""
import sys
from typing import Optional

from .. import wlproto as P
from ..wlproto import ProtocolError, Reader, msg
from .common import RECENT, TRACE, build_message, log_error, trace

HWC_SCALE = 1               # the HWC draws at scale 1 whatever the monitor's; we scale
FRACTIONAL_ONE = 120        # wp_fractional_scale_v1's 1.0
MODE_CURRENT = 1            # wl_output.mode flags


class EventsMixin:
    """Routes each event by the interface of the object it is for."""

    def on_event(self, obj: int, op: int, payload: bytes) -> Optional[list]:
        if obj == 1 and op == P.WL_DISPLAY_EV_ERROR:
            self._note_protocol_error(payload)
        RECENT.append(("<<", self.objs.get(obj) or self.mine.get(obj), obj, op, len(payload)))
        try:
            res = self._on_event(obj, op, payload)
        except Exception:  # noqa: BLE001  fail open: forward the event as it came
            log_error("error handling event {}@{}.{}".format(self.objs.get(obj), obj, op))
            res = [] if obj in self.mine else None
        if TRACE:
            trace("<<", obj, op, self.objs.get(obj) or self.mine.get(obj),
                  "" if res is None else "rewritten->{}".format(len(res)))
        return res

    def _note_protocol_error(self, payload: bytes) -> None:
        """The compositor is ending the connection: say why (server.Proxy counts these)."""
        self.protocol_error = True
        try:
            r = Reader(payload)
            bad, code, text = r.o(), r.u(), r.s()
            sys.stderr.write("wayland protocol error on object {} ({}): code {}: {}\n".format(
                bad, self.objs.get(bad) or self.mine.get(bad), code, text))
        except ProtocolError:
            pass

    def _on_event(self, obj: int, op: int, payload: bytes) -> Optional[list]:
        if obj in self.mine:
            self._own_object_event(obj, op, payload)
            return []
        if obj == self.initial_sync and op == P.WL_CALLBACK_EV_DONE:
            return self._initial_sync_done(obj, op, payload)
        r = Reader(payload)
        if obj == 1:
            return self._display_event(op, r)
        iface = self.objs.get(obj)
        handler = EVENT_HANDLERS.get(iface)
        return handler(self, obj, op, r, payload) if handler else None

    def _initial_sync_done(self, obj: int, op: int, payload: bytes) -> Optional[list]:
        """The HWC's first roundtrip is over: the output globals held back until now follow, after
        the dmabuf global we serve ourselves when the compositor has none."""
        pending, self.pending_outputs = self.pending_outputs, None
        self.initial_sync = None
        if self.serve_dmabuf():
            pending = [self.own_dmabuf_global(rid) for rid in self.registries] + pending
        return pending + [build_message(obj, op, payload)] if pending else None

    def _display_event(self, op: int, r) -> Optional[list]:
        if op == P.WL_DISPLAY_EV_DELETE_ID:
            dead = r.u()
            if dead in self.mine:
                del self.mine[dead]
                return []                 # one of our own ids: the HWC never had it
            self._forget(dead)
        return None

    # -- per interface ------------------------------------------------------------------------

    def _registry_event(self, obj: int, op: int, r, payload: bytes) -> Optional[list]:
        if op == P.WL_REGISTRY_EV_GLOBAL:
            name, interface, version = r.u(), r.s(), r.u()
            self.globals[name] = (interface, version)
            if interface == "wl_output" and self.pending_outputs is not None:
                # held back so the HWC's output roundtrip drains the dmabuf modifiers before its
                # dispatch thread starts
                self.pending_outputs.append(build_message(obj, op, payload))
                return []
        elif op == P.WL_REGISTRY_EV_GLOBAL_REMOVE:
            self.globals.pop(r.u(), None)
            if self.pending_outputs is not None:
                self.pending_outputs.append(build_message(obj, op, payload))
                return []
        return None

    def _shm_event(self, obj: int, op: int, r, payload: bytes) -> Optional[list]:
        if op == P.WL_SHM_EV_FORMAT:
            self.shm_formats.add(r.u())
        return None

    def _output_event(self, obj: int, op: int, r, payload: bytes) -> Optional[list]:
        out = self.outputs.setdefault(obj, {})
        if op == P.WL_OUTPUT_EV_SCALE:
            out["scale"] = r.i()
            return [msg(obj, op, "i", HWC_SCALE)]
        if op == P.WL_OUTPUT_EV_MODE:
            flags, w, h = r.u(), r.i(), r.i()
            if flags & MODE_CURRENT:
                out["mode"] = (w, h)
        elif op == P.WL_OUTPUT_EV_DONE and obj == self.surface_output:
            self.follow_display()        # once per change: done ends a burst of output events
        return None

    def _fractional_scale_event(self, obj: int, op: int, r, payload: bytes) -> Optional[list]:
        if op == P.WP_FRACTIONAL_SCALE_EV_PREFERRED:
            return [msg(obj, op, "u", FRACTIONAL_ONE)]
        return None

    def _surface_event(self, obj: int, op: int, r, payload: bytes) -> Optional[list]:
        if op == 0 and self.window and obj == self.window.surface:      # enter(output)
            self.surface_output = r.o()
            self.follow_display()
        return None

    def _wm_base_event(self, obj: int, op: int, r, payload: bytes) -> Optional[list]:
        if op != 0:
            return None
        # A ping, answered here: the compositor asks whether the window's client is alive, and that
        # is us. Android can't answer while it is frozen (idle_action, close_action) or while the
        # HWC's one thread waits on something, and the desktop would offer to kill the window.
        self.ping_stats["pings"] += 1
        self.ping_stats["pongs"] += 1
        self.to_server(msg(obj, P.XDG_WM_BASE_PONG, "u", r.u()))
        return []

    def _seat_event(self, obj: int, op: int, r, payload: bytes) -> Optional[list]:
        if op != 0:                                                  # capabilities
            return None
        caps = r.u()
        if self.cfg.wheel_zoom != "off" and not caps & P.WL_SEAT_CAPABILITY_TOUCH:
            # pinching needs a touchscreen in Android: offer the HWC one (pinch.py)
            self.fake_touch = True
            return [msg(obj, op, "u", caps | P.WL_SEAT_CAPABILITY_TOUCH)]
        return None

    def _data_offer_event(self, obj: int, op: int, r, payload: bytes) -> Optional[list]:
        if op == P.WL_DATA_OFFER_EV_OFFER and obj in self.offers:
            self.offers[obj].append(r.s())
        elif op == P.WL_DATA_OFFER_EV_ACTION and obj == self.file_drag:
            self.drag_action = r.u()
            return []
        return None

    def _data_source_event(self, obj: int, op: int, r, payload: bytes) -> Optional[list]:
        if op == P.WL_DATA_SOURCE_EV_CANCELLED and obj == self.own_source:
            self.own_source = None
        return None


EVENT_HANDLERS = {
    "wl_registry": EventsMixin._registry_event,
    "wl_shm": EventsMixin._shm_event,
    "wl_output": EventsMixin._output_event,
    "wp_fractional_scale_v1": EventsMixin._fractional_scale_event,
    "wl_surface": EventsMixin._surface_event,
    "xdg_wm_base": EventsMixin._wm_base_event,
    "xdg_toplevel": lambda self, obj, op, r, payload: self._toplevel_event(obj, op, r),
    "wl_seat": EventsMixin._seat_event,
    "wl_pointer": lambda self, obj, op, r, payload: self._pointer_event(obj, op, r, payload),
    "wl_touch": lambda self, obj, op, r, payload: self._touch_event(obj, op, r, payload),
    "wl_keyboard": lambda self, obj, op, r, payload: self._keyboard_event(obj, op, r),
    "wl_data_device": lambda self, obj, op, r, payload: self._data_device_event(obj, op, r, payload),
    "wl_data_offer": EventsMixin._data_offer_event,
    "wl_data_source": EventsMixin._data_source_event,
}
