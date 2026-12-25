# SPDX-License-Identifier: GPL-3.0-or-later
"""What the proxy keeps about the HWC's surfaces, its window, and a clipboard read."""
import os
import select
import threading
from typing import Callable, Optional

from .common import CLIP_IDLE, CLIP_MAX, CLIP_WAIT


class Clip:
    """Clipboard text of one selection offer, fetched by the proxy for the HWC.

    The HWC reads the clipboard on its only Wayland thread, blocking until the owner
    has sent it all, so a slow owner holds back its pongs and GNOME calls the window
    not responding. The proxy fetches the text itself (a thread reads the pipe) and
    answers the HWC's receive, waiting at most CLIP_WAIT."""

    def __init__(self, fd: Optional[int], stats: dict, data: bytes = b"",
                 on_text: Optional[Callable[[bytes], None]] = None):
        """fd: the owner's pipe to read, or None when the text is known already (data).
        on_text(data): called once, from the reader thread, when text was read."""
        self.data = data
        self.done = threading.Event()
        self.stats = stats
        self.on_text = on_text
        if fd is None:
            self.done.set()
        else:
            threading.Thread(target=self._read, args=(fd,), daemon=True, name="clip-read").start()

    def _read(self, fd):
        chunks, size = [], 0
        ready = select.poll()
        ready.register(fd, select.POLLIN)
        try:
            while size <= CLIP_MAX:
                if not ready.poll(CLIP_IDLE * 1000):
                    break
                b = os.read(fd, 65536)
                if not b:
                    self.data = b"".join(chunks)
                    break
                chunks.append(b)
                size += len(b)
        except OSError:
            pass
        finally:
            os.close(fd)
            self.done.set()
        if self.data and self.on_text:
            self.on_text(self.data)

    def answer(self, fd):
        """Write the text to the HWC's pipe once fetched (nothing if it takes too long)."""
        def run():
            try:
                if self.done.wait(CLIP_WAIT):
                    self.stats["answered"] += 1
                    view = memoryview(self.data)
                    while view:
                        view = view[os.write(fd, view):]
                else:
                    self.stats["late"] += 1
            except OSError:
                pass
            finally:
                os.close(fd)
        threading.Thread(target=run, daemon=True, name="clip-answer").start()


class Surf:
    __slots__ = ("id", "viewport", "parent", "sub", "dirty", "req_dest", "req_pos", "req_transform", "req_src",
                 "children", "fresh")

    def __init__(self, sid):
        self.id = sid
        self.viewport = None   # HWC's wp_viewport on this surface
        self.parent = None     # parent surface id (for subsurfaces)
        self.sub = None        # wl_subsurface id
        self.dirty = False     # HWC has pending (uncommitted) state on it
        self.req_dest = None   # destination the HWC asked for (unscaled)
        self.req_pos = None    # subsurface position the HWC asked for (unscaled)
        self.req_transform = 0  # buffer transform the HWC asked for
        self.req_src = None    # viewport source the HWC asked for (wl_fixed x, y, w, h)
        self.children = []
        self.fresh = False     # a buffer is attached that the next commit shows (an FPS frame)


class Window:
    """The HWC's full-UI toplevel and our frame around it."""

    def __init__(self, toplevel, xdg_surface, surface):
        self.toplevel = toplevel
        self.xdg_surface = xdg_surface
        self.surface = surface
        self.committed = False
        self.req_geometry = None
        self.fullscreen = False
        self.fs_size = None
        self.fill_size = None    # maximized/tiled: window size given by the compositor
        self.maximized = False
        self.resizing = False
        self.resize_axis = None
        self.pending_apply = False
        self.frame = None        # dict of our objects once created
        self.saved_zoom = None
        self.own_vp = None       # our wp_viewport on the surface, when the HWC has none (Android 11)
        self.raw_states = b""    # the states of the last configure the HWC got
        self.closing = False     # the HWC is destroying it: no event may name its surface
