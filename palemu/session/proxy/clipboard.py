# SPDX-License-Identifier: GPL-3.0-or-later
"""The clipboard, both ways, as the device's clipboard setting allows.

Host to Android: the HWC reads a new selection on its only Wayland thread and would block on a slow
owner, so the proxy fetches the text itself and answers the HWC's receive (model.Clip). Android to
host: the HWC's selection goes upstream as it is, or, nested in Weston on X11, into X11's clipboard.
"off" keeps the two apart; "focus" lets Android replace the host's copy only while it has focus.
"""
import os
import subprocess
import threading
from typing import Optional

from .. import wlproto as P
from ..wlproto import msg
from .common import CLIP_TYPES, FOCUSED, X11_COPY, X11_PASTE, build_message
from .model import Clip

X11_COPY_TIMEOUT_S = 2      # xclip/xsel hand the text over and exit; past this, something is stuck


def text_type(types) -> Optional[str]:
    """The first clipboard type we share that the offer or source has."""
    return next((m for m in CLIP_TYPES if m in types), None)


class ClipboardMixin:
    """Selections between the desktop and Android."""

    # -- objects ------------------------------------------------------------------------------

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

    def _data_device_event(self, did: int, op: int, r, payload: bytes) -> Optional[list]:
        if op == P.WL_DATA_DEVICE_EV_DATA_OFFER:
            offer = r.n()
            self.objs[offer] = "wl_data_offer"
            self.offers[offer] = []
            return None
        if op == P.WL_DATA_DEVICE_EV_SELECTION:
            return self._selection_event(did, op, r.o(), payload)
        return self._drag_event(did, op, r)

    def _data_offer_event(self, obj: int, op: int, r, payload: bytes) -> Optional[list]:
        if op == P.WL_DATA_OFFER_EV_OFFER and obj in self.offers:
            self.offers[obj].append(r.s())
        elif op == P.WL_DATA_OFFER_EV_ACTION and obj == self.file_drag:
            self.drag_action = r.u()
            return []                     # the HWC never saw this drag
        return None

    def _data_offer_request(self, offer: int, op: int, r) -> Optional[list]:
        if op == P.WL_DATA_OFFER_RECEIVE and offer in self.clips:
            fd = self.c2s.take_fd()
            if fd is not None:
                self.clips[offer].answer(fd)
                return []
        elif op == P.WL_DATA_OFFER_DESTROY:
            self.offers.pop(offer, None)
            self.clips.pop(offer, None)
        return None

    # -- host to Android ----------------------------------------------------------------------

    def _selection_event(self, did: int, op: int, offer: Optional[int], payload: bytes) -> Optional[list]:
        if self.cfg.clipboard == "off":
            return []                     # the host's clipboard never reaches Android
        if self.cfg.nested and offer and self.clip_source and not self.offers.get(offer):
            # our own typeless source (_offer_x11_clipboard): the HWC gets it with the text type
            self.offers[offer] = [CLIP_TYPES[0]]
            self._fetch_selection(offer)
            return [msg(offer, P.WL_DATA_OFFER_EV_OFFER, "s", CLIP_TYPES[0]), build_message(did, op, payload)]
        self._fetch_selection(offer)
        return None

    def _fetch_selection(self, offer: Optional[int]) -> None:
        """A new selection: start fetching its text for the HWC (model.Clip)."""
        mime = text_type(self.offers.get(offer, ()))
        if not offer or mime is None:
            return
        if self.own_source and (self.fresh_copy or not self.cfg.nested):
            # the HWC's own text: fetching it would wait on the HWC, which is busy reading
            self.fresh_copy = False
            self.clips[offer] = Clip(None, self.clip_stats)
            return
        rfd, wfd = os.pipe()
        if self.cfg.nested:
            self._paste_from_x11(wfd)
        else:
            self.to_server(msg(offer, P.WL_DATA_OFFER_RECEIVE, "s", mime), fds=[wfd])
        self.clips[offer] = Clip(rfd, self.clip_stats)

    @staticmethod
    def _paste_from_x11(wfd: int) -> None:
        """Nested: X11's clipboard is the one shared with the desktop, not Weston's."""
        try:
            paste = subprocess.Popen(X11_PASTE, stdin=subprocess.DEVNULL, stdout=wfd, stderr=subprocess.DEVNULL)
            threading.Thread(target=paste.wait, daemon=True, name="clip-x11").start()     # reaped
        except OSError:
            pass
        os.close(wfd)

    def _offer_x11_clipboard(self) -> None:
        """Nested, on each focus: a new selection of ours, so Weston offers it to the HWC, which
        reads the clipboard only then, and gets X11's text (_fetch_selection). Weston itself
        offers nothing on an X11 focus. Our source offers no type: Weston's clipboard would read
        it (and our source can't take the fd); the type is added to the offer the HWC gets."""
        manager, device = self.data_device
        old, src = self.clip_source, self.new_id("clip_source")
        self.clip_source = src
        self.to_server(msg(manager, P.WL_DATA_DEVICE_MANAGER_CREATE_DATA_SOURCE, "n", src))
        self.to_server(msg(device, P.WL_DATA_DEVICE_SET_SELECTION, "ou", src, self.last_serial))
        # Only now, replaced: Weston also cancels a source whose offer the HWC destroys (after
        # each read), and a destroyed selection becomes none, which empties the HWC's copy
        if old:
            self.to_server(msg(old, P.WL_DATA_SOURCE_DESTROY))

    # -- Android to host ----------------------------------------------------------------------

    def _data_source_request(self, obj: int, op: int, r) -> None:
        if op == P.WL_DATA_SOURCE_OFFER and obj in self.source_types:
            self.source_types[obj].append(r.s())
        return None

    def _data_source_event(self, obj: int, op: int, r, payload: bytes) -> None:
        if op == P.WL_DATA_SOURCE_EV_CANCELLED and obj == self.own_source:
            self.own_source = None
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

    def _copy_to_x11(self, source: int) -> None:
        """Nested: Android copied: ask the HWC's source for the text and put it in X11's clipboard.
        In "focus" mode only while the window has focus: a background app can't replace what the
        user copied on the host (an address, a command)."""
        if self.cfg.clipboard == "focus" and not FOCUSED:
            return
        mime = text_type(self.source_types.get(source, ()))
        if mime is None:
            return
        rfd, wfd = os.pipe()
        self.to_client(msg(source, P.WL_DATA_SOURCE_EV_SEND, "s", mime), fds=[wfd])
        self.watch(rfd, lambda data: threading.Thread(
            target=_set_x11_clipboard, args=(data,), daemon=True, name="clip-x11").start())


def _set_x11_clipboard(data: bytes) -> None:
    try:
        subprocess.run(X11_COPY, input=data, timeout=X11_COPY_TIMEOUT_S, check=False,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        pass
