# SPDX-License-Identifier: GPL-3.0-or-later
"""One proxied HWC connection: its state, and the mixins that handle each job."""
import os
import time

from .. import wlproto as P
from ..wlproto import HEADER
from ..wlproto import msg
from .common import GRIP_KINDS, MY_ID_BASE, TRACE, log_error, trace
from .geometry import GeometryMixin
from .requests import RequestsMixin
from .surfaces import SurfacesMixin
from .buffers import BuffersMixin
from .events import EventsMixin
from .input import InputMixin
from .clipboard import ClipboardMixin
from .dragdrop import DragDropMixin
from .chrome import ChromeMixin
from .actions import ActionsMixin
from .pinch import PinchMixin
from .fingers import FingersMixin
from .controls import ControlsMixin
from .pad import PadMixin
from .sync import SyncMixin
from .macros import MacroMixin
from .fpscount import FpsMixin
from .overlay import OverlayMixin
from .windowstate import WindowStateMixin
from .voice import VoiceMixin


class Session(GeometryMixin, RequestsMixin, SurfacesMixin, BuffersMixin, EventsMixin, WindowStateMixin,
              InputMixin, ClipboardMixin, DragDropMixin, FingersMixin, PinchMixin, ControlsMixin, PadMixin, SyncMixin, MacroMixin, FpsMixin, OverlayMixin, VoiceMixin, ChromeMixin, ActionsMixin):
    """Protocol brain of one proxied connection (one HWC client)."""

    def __init__(self, cfg, emit):
        self.cfg = cfg
        self.emit = emit
        self.c2s = None          # Streams, set by the connection
        self.s2c = None
        self.objs = {}           # client object id -> interface name
        self.registries = set()
        self.globals = {}        # name -> (interface, version)
        self.initial_sync = None
        self.pending_outputs = []  # announce outputs last during the initial registry roundtrip
        self.surfaces = {}       # id -> Surf
        self.viewports = {}      # viewport id -> surface id
        self.subsurfaces = {}    # subsurface id -> surface id
        self.xdg_surfaces = {}   # xdg_surface id -> surface id
        self.toplevels = {}      # toplevel id -> {"xdg": id, "surface": id, "app_id": str|None}
        self.seat = None
        self.pointer = None
        self.keyboard = None
        self.touch = None
        self.outputs = {}        # output id -> {"mode": (w,h), "scale": int}
        self.comp_version = 0    # of the HWC's wl_compositor (buffer transforms need 2)
        self.surface_output = None  # the one the window is on (_shown_on)
        self.entered = []        # those it shows on, the last it came to last
        self.shown_turn = 0      # the turn the tree's buffer transforms were last set for
        self.window = None
        self.zoom = None         # current zoom factor (float), None until known
        self.res = (cfg.width, cfg.height) if cfg.width and cfg.height else None
        self.match = self.res is None    # 0x0: Android's display matches the monitor (follow_display)
        # proxy-owned objects
        self.next_id = MY_ID_BASE
        self.mine = {}           # id -> kind
        self.my_globals = {}     # interface -> our bound object id
        self.shm = None          # the HWC's wl_shm, and the formats the compositor takes through it
        self.shm_formats = set()
        self.dmabuf_planes = {}  # cpu_buffers: params id -> [(fd copy, offset, stride, modifier)]
        self.copies = {}         # cpu_buffers through a GPU: buffer id -> (gbm buffer, width, height, our memory, stride)
        self.dmabuf_kept = set()  # (planes, modifier, format) passed on as dmabufs, noted once each
        self.own_dmabuf = set()   # zwp_linux_dmabuf_v1 and params ids served here, not by the compositor
        self.tr = None            # the connection's Translator
        # input routing
        self.last_serial = 0
        self.ptr_focus = None    # ("mine", surface) | ("tree", surface) | None
        self.ptr_pos = (0.0, 0.0)
        self.ptr_group_forwarded = False
        self.ptr_group_dropped = False
        self.enter_serial = 0
        self.touches = {}        # touch id -> "mine" | surface id
        self.mods = 0            # the keyboard's depressed and latched modifiers
        self.ctrl_down = set()   # the Ctrl keys Android was told are down (input.clipboard_key)
        self.kbd_focus = None    # the surface with keyboard focus, as the HWC knows it
        self.kbd_held = False    # focus is on our frame with no window yet: keys are held back
        self.swallowed_keys = set()   # keys whose press we kept (F11, Esc): their release too
        self.ptr_android = None  # (surface, x, y): the pointer over Android, in the HWC's coordinates
        self.ptr_raw = (0.0, 0.0)  # ... and where it was on that surface, as the compositor said
        self.ptr_view = None     # ... and on the picture as shown, in Android's pixels (skills aim by it)
        self.fake_touch = False  # the compositor has no touch: the HWC gets a wl_touch of ours
        self.own_touch = None    # that wl_touch
        self.fingers = {}        # our own fingers on Android (fingers.py): key -> touch id
        self.fingers_moved = False   # finger events sent since the last touch frame
        self.pinch = None        # the pinch in progress (pinch_by)
        self.gesture_due = None  # (monotonic time,) of its next step
        self.touch_group = [False, False]   # forwarded, dropped
        self.hover = {}          # our surface kind -> hovered action
        self.pressed = None      # (surface kind, action)
        self.last_title_click = 0.0
        self.tip_due = None      # (monotonic time, toolbar action) to show a tooltip at
        self.follow_due = None   # (monotonic time, monitor mode) to give Android at (follow_display)
        self.tip_shown = None    # toolbar action whose tooltip is up
        self.tb_scroll = 0       # how far the toolbar's entries are scrolled up (short windows)
        self.cursor_dev = None
        self.cursor_shown = None  # the shape we last set over our frame
        self.cursor_surface = None  # the HWC's cursor (Android's pointer, drawn turned with its display)
        self.pings = {}           # serial -> time the compositor pinged
        self.ping_stats = {"pings": 0, "pongs": 0, "max_latency": 0.0, "last_latency": 0.0}
        self.offers = {}          # wl_data_offer id -> mime types offered
        self.clips = {}           # selection offer id -> Clip
        self.clip_stats = {"answered": 0, "late": 0}
        self.own_source = None    # the HWC's wl_data_source while it owns the selection
        self.own_text = b""       # its text, read when it copied (Android pastes it back from us)
        self.copy_wait = None     # a source the HWC set as selection, its text still being read
        self.copy_due = None      # (deadline, device, source, serial) of that held selection
        self.announced = None     # the text Android has as its own copy, as far as we know
        self.source_types = {}    # the HWC's wl_data_source id -> mime types it offers
        self.data_device = None   # (wl_data_device_manager, wl_data_device) of the HWC
        self.clip_source = None   # nested: our latest wl_data_source (_offer_x11_clipboard)
        self.fresh_copy = False   # nested: the next selection is the HWC's new copy (not X11's)
        self.dnd_version = 1      # of the HWC's wl_data_device_manager (actions and finish need 3)
        self.file_drag = None     # offer of the file drag over the window, kept from the HWC
        self.drag_action = 0      # what the compositor chose for it
        self.drag_surface = None  # Android's surface under a drag the HWC gets
        self.watch = None         # (fd, done(bytes)) -> read fd to EOF from the main loop
        self.voice_init()         # the mic button, its pill and paste (voice.py)
        self.controls_init()      # game controls (controls.py) and their overlay (overlay.py)
        self.overlay_init()
        self.sync_init()
        self.macro_init()
        self.fps_init()

    # -- helpers ------------------------------------------------------------------
    def new_id(self, kind):
        i = self.next_id
        self.next_id += 1
        self.mine[i] = kind
        return i

    def to_server(self, data, fds=()):
        if TRACE:
            o, w = HEADER.unpack_from(data)
            trace(">>+", o, w & 0xffff, self.objs.get(o) or self.mine.get(o), "injected")
        self.c2s.inject(data, fds)

    def to_client(self, data, fds=()):
        if TRACE:
            o, w = HEADER.unpack_from(data)
            trace("<<+", o, w & 0xffff, self.objs.get(o) or self.mine.get(o), "injected")
        self.s2c.inject(data, fds)

    def in_tree(self, sid):
        """Is the surface the full-UI toplevel or one of the HWC's subsurfaces of it?"""
        w = self.window
        if not w or sid is None:
            return False
        if sid == w.surface:
            return True
        s = self.surfaces.get(sid)
        return bool(s and s.parent == w.surface)

    def tick(self) -> bool:
        """From the main loop, once a delay may have passed: the monitor's new mode, a tooltip, the
        pinch's next step. True if messages were queued."""
        now, queued = time.monotonic(), False
        if self.follow_due and now >= self.follow_due[0]:
            self.follow_due = None
            queued = self._apply_monitor_mode()
        if self.tip_due and now >= self.tip_due[0]:
            action, self.tip_due = self.tip_due[1], None
            queued = self._show_tip(action) or queued
        if self.gesture_due and now >= self.gesture_due[0]:
            self.gesture_due = None
            queued = self._pinch_step(now) or queued
        if self.controls_due and now >= self.controls_due[0]:
            self.controls_due = None
            queued = self.controls_step(now) or queued
        if self.copy_due and now >= self.copy_due[0]:
            self.copy_overdue()
            queued = True
        if self.macro_due and now >= self.macro_due[0]:
            self.macro_due = None
            queued = self.macro_step(now) or queued
        if self.voice_due and now >= self.voice_due[0]:
            queued = self.voice_step(now) or queued
        due = self.fps_due()
        if due and now >= due[0]:
            queued = self.fps_tick(now) or queued
        return queued

    def request_apply(self):
        """Bring geometry/frame up to date, as soon as the HWC's stream allows."""
        if self.c2s.feeding:
            self._apply_wanted = True
            return
        self.apply_now()

    def post_feed_c2s(self):
        if getattr(self, "_apply_wanted", False):
            self._apply_wanted = False
            self.apply_now()

    def _drop_window(self):
        w = self.window
        if not w:
            return
        w.closing = True
        frame, w.frame = w.frame, None      # nothing is drawn on it any more
        self._let_go()
        if w.own_vp:
            self.to_server(msg(w.own_vp, P.WP_VIEWPORT_DESTROY))
        if frame:
            for key in ("tip_sub", "title_sub", "toolbar_sub", "border_sub", "border_vp", "backdrop_sub",
                        "backdrop_vp", "grip_left_sub", "grip_left_vp", "grip_bottom_sub", "grip_bottom_vp",
                        "overlay_sub", "voice_sub"):
                oid = frame.get(key)
                if oid:
                    op = P.WL_SUBSURFACE_DESTROY if key.endswith("_sub") else P.WP_VIEWPORT_DESTROY
                    self.to_server(msg(oid, op))
            for key in ("tip", "title", "toolbar", "border", "backdrop", "overlay", "voice") + GRIP_KINDS:
                oid = frame.get(key)
                if oid:
                    self.to_server(msg(oid, P.WL_SURFACE_DESTROY))
        self.window = None
        self.entered = []
        self.tip_due = self.tip_shown = None
        self.ctl_editing = False
        self.ovl_size, self.ovl_shown, self.ovl_input = None, False, None
        self.voice_shown = False

    def _let_go(self) -> None:
        """The window goes: what it holds or plays is let go of while it still leads the devices that
        follow it (sync.py), and the session hears that a walk, a macro and the mic ended."""
        self.pressed = None
        self.hold_end("voice", over=False)
        self.mac_rec = None
        self.controls_release()
        self.macro_stop()
        self._macro_state()
        self.sync_lift()

    def _forget_surface(self, sid):
        s = self.surfaces.pop(sid, None)
        if s and s.parent in self.surfaces:
            try:
                self.surfaces[s.parent].children.remove(sid)
            except ValueError:
                pass

    def _forget(self, oid):
        iface = self.objs.pop(oid, None)
        self.source_types.pop(oid, None)
        if self.data_device and oid in self.data_device:
            self.data_device = None
        copy = self.copies.pop(oid, None)
        if copy:
            self.cfg.gpu.free(copy[0])
            copy[3].close()
        if iface == "wl_surface":
            self._forget_surface(oid)
        # libwayland-client reuses ids: a stale one would name an object of another interface
        if oid == self.pointer:
            self.pointer_gone()
        for attr in ("seat", "shm", "pointer", "keyboard", "touch", "cursor_surface", "own_source"):
            if getattr(self, attr) == oid:
                setattr(self, attr, None)
        if self.drag_surface == oid:
            self.drag_surface = None
        if self.ptr_focus and self.ptr_focus[1] == oid:
            self.ptr_focus = None
        self.viewports.pop(oid, None)
        self.subsurfaces.pop(oid, None)
        self.xdg_surfaces.pop(oid, None)
        self.toplevels.pop(oid, None)
        out = self.outputs.pop(oid, None)
        if out is not None:
            if out.get("xdg"):
                self.to_server(msg(out["xdg"], P.ZXDG_OUTPUT_DESTROY))
            self._output_left(oid)
            if self.surface_output == oid:
                self.surface_output = None
        self.registries.discard(oid)

    def close(self):
        """The connection is gone: let go of the GPU's buffers and the dmabuf fds kept for params."""
        if self.window:
            self.window.frame = None        # nothing is drawn on it any more
            try:
                self._let_go()
            except Exception:  # noqa: BLE001  what is left below has to go all the same
                log_error("error letting go of the window")
        self._focus(False)
        for oid in list(self.copies):
            self._forget(oid)
        for planes in self.dmabuf_planes.values():
            for plane in planes:
                os.close(plane[0])
        self.dmabuf_planes.clear()
