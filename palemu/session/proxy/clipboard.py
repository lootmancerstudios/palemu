# SPDX-License-Identifier: GPL-3.0-or-later
import os
import subprocess
import threading
from .. import wlproto as P
from ..wlproto import msg
from .common import CLIP_TYPES, FOCUSED, URI_LIST, X11_COPY, X11_PASTE, apk_paths, build_message
from .model import Clip


class ClipboardMixin:
    """The clipboard both ways, and files dropped on the window."""

    def _data_device_event(self, did, op, r, payload):
        if op == P.WL_DATA_DEVICE_EV_DATA_OFFER:
            offer = r.n()
            self.objs[offer] = "wl_data_offer"
            self.offers[offer] = []
            return None
        if op == P.WL_DATA_DEVICE_EV_SELECTION:
            offer = r.o()
            if self.cfg.clipboard == "off":
                return []                   # the host's clipboard never reaches Android
            if self.cfg.nested and offer and self.clip_source and not self.offers.get(offer):
                self.offers[offer] = [CLIP_TYPES[0]]      # our source's (_offer_x11_clipboard)
                self._clip_selection(offer)
                return [msg(offer, P.WL_DATA_OFFER_EV_OFFER, "s", CLIP_TYPES[0]), build_message(did, op, payload)]
            self._clip_selection(offer)
            return None
        if op == P.WL_DATA_DEVICE_EV_ENTER:
            serial, sid, x, y, offer = r.u(), r.o(), r.f(), r.f(), r.o()
            self.file_drag = None
            if URI_LIST in self.offers.get(offer, ()) and (sid in self.mine or self.in_tree(sid)):
                return self._file_drag(offer, serial)
            if sid in self.mine:
                return []
            if self.in_tree(sid):
                self._dnd_surface = sid
                ux, uy = self.unscale_point(sid, x, y)
                return [msg(did, op, "uoffo", serial, sid, ux, uy, offer)]
            self._dnd_surface = None
            return None
        if self.file_drag and op in (P.WL_DATA_DEVICE_EV_MOTION, P.WL_DATA_DEVICE_EV_LEAVE,
                                     P.WL_DATA_DEVICE_EV_DROP):
            if op == P.WL_DATA_DEVICE_EV_DROP:
                self._drop_files(self.file_drag)
            elif op == P.WL_DATA_DEVICE_EV_LEAVE:          # also after a drop: never the HWC's
                self.file_drag = None
            return []
        if op == P.WL_DATA_DEVICE_EV_MOTION and getattr(self, "_dnd_surface", None):
            t, x, y = r.u(), r.f(), r.f()
            ux, uy = self.unscale_point(self._dnd_surface, x, y)
            return [msg(did, op, "uff", t, ux, uy)]
        return None

    def _file_drag(self, offer, serial):
        """Files dragged onto the window: accept them as copies, unseen by the HWC."""
        self._dnd_surface = None
        self.file_drag, self.drag_action = offer, 0
        self.to_server(msg(offer, P.WL_DATA_OFFER_ACCEPT, "us", serial, URI_LIST))
        if self.dnd_version >= 3:
            copy = P.DND_ACTION_COPY
            self.to_server(msg(offer, P.WL_DATA_OFFER_SET_ACTIONS, "uu", copy, copy))
        return []

    def _drop_files(self, offer):
        """Read the dropped file list; report its APKs, then end the drag for the source."""
        if not self.watch:
            return
        finish = self.dnd_version >= 3 and self.drag_action != 0   # finish without an action is an error
        rfd, wfd = os.pipe()
        self.to_server(msg(offer, P.WL_DATA_OFFER_RECEIVE, "s", URI_LIST), fds=[wfd])

        def done(data):
            for path in apk_paths(data):
                self.emit("install " + path)
            if finish and offer in self.offers:            # the HWC may have destroyed it meanwhile
                self.to_server(msg(offer, P.WL_DATA_OFFER_FINISH))
        self.watch(rfd, done)

    def _clip_selection(self, offer):
        """A new selection: start fetching its text for the HWC (see Clip)."""
        mime = next((m for m in CLIP_TYPES if m in self.offers.get(offer, ())), None)
        if not offer or mime is None:
            return
        if self.own_source and (self.fresh_copy or not self.cfg.nested):
            # The HWC's own text: fetching it would wait on the HWC, which is busy reading
            self.fresh_copy = False
            self.clips[offer] = Clip(None, self.clip_stats)
            return
        rfd, wfd = os.pipe()
        if self.cfg.nested:
            # X11's clipboard is the one shared with the desktop (Weston's offer: on each focus)
            try:
                paste = subprocess.Popen(X11_PASTE, stdin=subprocess.DEVNULL, stdout=wfd, stderr=subprocess.DEVNULL)
                threading.Thread(target=paste.wait, daemon=True, name="clip-x11").start()   # reaped
            except OSError:
                pass
            os.close(wfd)
        else:
            self.to_server(msg(offer, P.WL_DATA_OFFER_RECEIVE, "s", mime), fds=[wfd])
        self.clips[offer] = Clip(rfd, self.clip_stats)

    def _offer_x11_clipboard(self):
        """Nested, on each focus: a new selection of ours, so Weston offers it to the HWC, which
        reads the clipboard only then, and gets X11's text (_clip_selection). Weston itself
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

    def _copy_to_x11(self, source):
        """Nested: Android copied: ask the HWC's source for the text and put it in X11's clipboard.
        In "focus" mode only while the window has focus: a background app can't replace what the
        user copied on the host (an address, a command)."""
        if self.cfg.clipboard == "focus" and not FOCUSED:
            return
        mime = next((m for m in CLIP_TYPES if m in self.source_types.get(source, ())), None)
        if mime is None:
            return
        rfd, wfd = os.pipe()
        self.to_client(msg(source, P.WL_DATA_SOURCE_EV_SEND, "s", mime), fds=[wfd])

        def copy(data):
            def run():
                try:
                    subprocess.run(X11_COPY, input=data, timeout=2, check=False,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                except (OSError, subprocess.TimeoutExpired):
                    pass
            threading.Thread(target=run, daemon=True, name="clip-x11").start()
        self.watch(rfd, copy)

    def _offer_request(self, offer, op):
        if op == P.WL_DATA_OFFER_RECEIVE and offer in self.clips:
            fd = self.c2s.take_fd()
            if fd is not None:
                self.clips[offer].answer(fd)
                return []
        elif op == P.WL_DATA_OFFER_DESTROY:
            self.offers.pop(offer, None)
            self.clips.pop(offer, None)
        return None
