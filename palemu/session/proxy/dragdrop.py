# SPDX-License-Identifier: GPL-3.0-or-later
"""Drag and drop over the window.

A drag over Android goes on to the HWC, its positions mapped to Android's pixels. Files dragged
onto the window are ours instead: the HWC never sees the drag, and the APKs among them are
reported to the session, which installs them.
"""
import os
from typing import Optional

from .. import wlproto as P
from ..wlproto import msg
from .common import URI_LIST, apk_paths

# a file drag's events after its enter, all kept from the HWC
FILE_DRAG_EVENTS = (P.WL_DATA_DEVICE_EV_MOTION, P.WL_DATA_DEVICE_EV_LEAVE, P.WL_DATA_DEVICE_EV_DROP)


class DragDropMixin:
    """Routes drags to Android, or takes the files dropped on the window."""

    def _drag_event(self, did: int, op: int, r) -> Optional[list]:
        if op == P.WL_DATA_DEVICE_EV_ENTER:
            return self._drag_enter(did, op, r)
        if self.file_drag and op in FILE_DRAG_EVENTS:
            if op == P.WL_DATA_DEVICE_EV_DROP:
                self._drop_files(self.file_drag)
            elif op == P.WL_DATA_DEVICE_EV_LEAVE:      # also after a drop: never the HWC's
                self.file_drag = None
            return []
        if op == P.WL_DATA_DEVICE_EV_MOTION and self.drag_surface:
            t, x, y = r.u(), r.f(), r.f()
            ux, uy = self.unscale_point(self.drag_surface, x, y)
            return [msg(did, op, "uff", t, ux, uy)]
        return None

    def _drag_enter(self, did: int, op: int, r) -> Optional[list]:
        serial, sid, x, y, offer = r.u(), r.o(), r.f(), r.f(), r.o()
        self.file_drag = None
        on_window = sid in self.mine or self.in_tree(sid)
        if on_window and URI_LIST in self.offers.get(offer, ()):
            return self._take_file_drag(offer, serial)
        if sid in self.mine:
            return []
        if self.in_tree(sid):
            self.drag_surface = sid
            ux, uy = self.unscale_point(sid, x, y)
            return [msg(did, op, "uoffo", serial, sid, ux, uy, offer)]
        self.drag_surface = None
        return None

    def _take_file_drag(self, offer: int, serial: int) -> list:
        """Files dragged onto the window: accept them as copies, unseen by the HWC."""
        self.drag_surface = None
        self.file_drag, self.drag_action = offer, 0
        self.to_server(msg(offer, P.WL_DATA_OFFER_ACCEPT, "us", serial, URI_LIST))
        if self.dnd_version >= 3:
            copy = P.DND_ACTION_COPY
            self.to_server(msg(offer, P.WL_DATA_OFFER_SET_ACTIONS, "uu", copy, copy))
        return []

    def _drop_files(self, offer: int) -> None:
        """Read the dropped file list; report its APKs, then end the drag for the source."""
        if not self.watch:
            return
        # finish without a chosen action is a protocol error
        finish = self.dnd_version >= 3 and self.drag_action != 0
        rfd, wfd = os.pipe()
        self.to_server(msg(offer, P.WL_DATA_OFFER_RECEIVE, "s", URI_LIST), fds=[wfd])

        def done(data: bytes) -> None:
            for path in apk_paths(data):
                self.emit("install " + path)
            if finish and offer in self.offers:        # the HWC may have destroyed it meanwhile
                self.to_server(msg(offer, P.WL_DATA_OFFER_FINISH))
        self.watch(rfd, done)
