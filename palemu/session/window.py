# SPDX-License-Identifier: GPL-3.0-or-later
"""The device's window: the Wayland proxy that draws it, and what the proxy reports.

The session starts the proxy (session/proxy) between Android's HWC and the desktop. The proxy
writes one event per line on its stdout: the window was closed or resized, a toolbar button was
pressed, a file was dropped. It reads Android's display rotation and the session's own news on its
stdin, a pipe the daemon also writes to (WatchRotation).
"""
import logging
import os
import subprocess
import time

import dbus
from gi.repository import GLib

from .. import gpu, paths
from ..client import error_text, open_settings, open_tool
from ..instance import Instance
from .notices import notify

log = logging.getLogger("palemu.session")

READY_TIMEOUT_S = 15
ZOOM_SAVE_DELAY_MS = 1000   # a resize sends a zoom per frame: the last one is saved
FOCUS_SETTLE_MS = 1000      # clicking from window to window doesn't flap eco mode or the sound
RESTART_TIMEOUT_S = 300     # a start may fetch images: as Start
READ_SIZE = 65536

# Toolbar buttons and window requests: proxy event -> Session method
ACTIONS = {
    "action screenshot": "screenshot",
    "action install": "pick_apk",
    "action settings": "open_settings_app",
    "action restart": "restart_from_settings",
    "action macros": "open_macros_app",
    "action location": "open_location_app",
    "action record": "toggle_recording",
    "action rotate": "rotate",
    "action voice start": "voice_start",           # the mic button held (voice.py)
    "action voice finish": "voice_finish",
    "action voice cancel": "voice_cancel",
    "fullscreen": "toggle_x11_fullscreen",
}
# What the user is told when one of these fails; for the others, that it didn't work
FAILED = {"action screenshot": "Screenshot failed", "action install": "Install failed",
          "action record": "Recording failed"}


def color_scheme() -> str:
    """The desktop's light or dark style, which the window's frame follows."""
    try:
        out = subprocess.run(["gsettings", "get", "org.gnome.desktop.interface", "color-scheme"],
                             capture_output=True, text=True, timeout=3).stdout
        return "light" if "light" in out else ("dark" if "dark" in out else "light")
    except (OSError, subprocess.TimeoutExpired):
        return "dark"


class WindowMixin:
    """Starts the proxy and acts on its events."""

    def cpu_buffers(self, render: dict) -> str:
        """How the proxy shows Android's dmabufs (see PrepareGpu). Weston on X11 draws in
        software and takes none, so then always as shared memory: mapped where they are, or
        copied through the GPU that drew them."""
        cpu = render["cpu_buffers"]
        if cpu or getattr(self, "weston", None) is None or render["mode"] == "software":
            return cpu
        if render["mode"] == "vkms":                  # our vkms device's linear buffers
            return "shared"
        setting, gpus = self.inst.get("gpu"), gpu.gpus()
        node = next((g.node for g in gpus if g.pci == setting), None)
        if node is None and render["mode"] == "nvidia":
            node = next((g.node for g in gpus if g.driver == "nvidia"), None)
        return node or gpu.host_gpu() or ""

    def start_proxy(self, upstream: str, cpu_buffers: str = "") -> str:
        """Start the proxy between the HWC and upstream (the desktop's socket, or Weston's);
        returns the socket it listens on for the HWC."""
        listen = os.path.join(paths.user_runtime_dir(self.iid), "wayland-0")
        env = paths.module_env()
        os.makedirs(paths.user_runtime_dir(self.iid), mode=0o700, exist_ok=True)
        # Android's display rotation reaches the proxy on its stdin, written by the daemon (watch_rotation)
        rot_r, self.rotation_w = os.pipe()
        trace = os.environ.get("PALEMU_PROXY_TRACE") == "1"
        self.proxy = subprocess.Popen(
            self._proxy_argv(listen, upstream, cpu_buffers), stdout=subprocess.PIPE, stdin=rot_r, env=env,
            stderr=open(os.path.join(paths.user_runtime_dir(self.iid), "proxy.log"), "w") if trace else None)
        os.close(rot_r)
        self._wait_ready()
        os.set_blocking(self.proxy_fd, False)
        GLib.io_add_watch(self.proxy_fd, GLib.PRIORITY_DEFAULT, GLib.IO_IN | GLib.IO_HUP, self.on_proxy)
        if self.proxy_buf:
            GLib.idle_add(lambda: (self._proxy_lines(), False)[1])
        return listen

    def _proxy_argv(self, listen: str, upstream: str, cpu_buffers: str) -> list:
        inst = self.inst
        android = self.daemon.get(self.iid)["android"]   # #0 follows stock's images, not its config default
        return (paths.python_module("palemu.session.proxy") + ["--listen", listen,
                 "--upstream", upstream, "--id", self.iid, "--name", inst.name,
                 "--width", inst.get("width"), "--height", inst.get("height"), "--zoom", inst.get("zoom"),
                 "--theme", color_scheme(), "--close-action", inst.get("close_action"),
                 "--clipboard", inst.get("clipboard"), "--wheel-zoom", inst.get("wheel_zoom"),
                 "--controls", inst.get("controls")]
                + (["--cpu-buffers", cpu_buffers] if cpu_buffers else [])
                + (["--logical-pointer"] if android == "11" else [])
                + (["--nested"] if getattr(self, "weston", None) is not None else []))

    def _wait_ready(self) -> None:
        """The proxy's first line is "ready". Read with raw reads, here and after: a buffered
        readline() under a GLib fd watch can leave complete lines stuck in Python's buffer."""
        self.proxy_fd = self.proxy.stdout.fileno()
        self.proxy_buf = b""
        deadline = time.time() + READY_TIMEOUT_S
        while b"\n" not in self.proxy_buf and time.time() < deadline:
            chunk = os.read(self.proxy_fd, 4096)
            if not chunk:
                break
            self.proxy_buf += chunk
        line, _, self.proxy_buf = self.proxy_buf.partition(b"\n")
        if line.strip() != b"ready":
            raise RuntimeError("Wayland proxy failed to start")

    # -- the proxy's events -------------------------------------------------------------------

    def on_proxy(self, fd: int, cond) -> bool:
        try:
            chunk = os.read(self.proxy_fd, READ_SIZE)
        except BlockingIOError:
            return True
        except OSError:
            chunk = b""
        if not chunk:
            self._proxy_gone()
            return False
        self.proxy_buf += chunk
        self._proxy_lines()
        return True

    def _proxy_gone(self) -> None:
        code = self.proxy.poll() if self.proxy else None
        log.warning("Wayland proxy exited (code %s); see ~/.cache/palemu/proxy-%s.log", code, self.iid)
        if self.stopping:
            return
        if getattr(self, "weston", None) is not None and self.weston.poll() is not None:
            log.info("device window closed")      # its X11 window: Weston, then the proxy, ended
        else:
            # Without its proxy the instance has no window, and starting it again can't give it
            # one: stop it, so it can be started afresh
            self.failure = ("window", "")
        self.on_signal()

    def _proxy_lines(self) -> None:
        while b"\n" in self.proxy_buf:
            line, _, self.proxy_buf = self.proxy_buf.partition(b"\n")
            ev = line.decode("utf-8", "replace").strip()
            try:
                self.handle_proxy_event(ev)
            except Exception as e:  # noqa: BLE001
                # GLib drops a watch whose callback raises: nothing the window says after this one
                # would be heard, closing it included
                self._event_failed(ev, e)

    def _event_failed(self, ev: str, e: Exception) -> None:
        what = " ".join(ev.split()[:2])              # not the text of an "action type"
        log.error("the window's \"%s\" failed", what, exc_info=e)
        if ev.startswith(("action ", "install ")) or ev in ("close", "fullscreen"):      # the user's doing
            notify(FAILED.get(what, "That didn't work"), error_text(e) or type(e).__name__,
                   "dialog-error-symbolic")

    def handle_proxy_event(self, ev: str) -> None:
        if ev in ACTIONS:
            getattr(self, ACTIONS[ev])()
        elif ev in ("focus 0", "focus 1"):
            self.window_focus(ev == "focus 1")
        elif ev == "clipboard" and getattr(self, "unlocked", False):
            # the PC's text reached Android: the daemon makes it Android's own copy, which web
            # pages need to paste it (daemon/clipboard.py). Before Android's user is unlocked its
            # clipboard service may not answer: the next copy on the PC is announced
            self._async("AnnounceClipboard", self.iid)
        elif ev == "sync changed":
            self.eco_apply()
        elif ev in ("macro running 0", "macro running 1"):
            self.eco_macro(ev.endswith("1"))
        elif ev.startswith("error "):
            self._window_rejected(ev.split()[1])
        elif ev == "close" and self.started:
            self._window_closed()
        elif ev.startswith("zoom "):
            # remember the window size the user picked (debounced)
            self.pending_zoom = ev.split()[1]
            if not getattr(self, "_zoom_timer", None):
                self._zoom_timer = GLib.timeout_add(ZOOM_SAVE_DELAY_MS, self._save_zoom)
        elif ev.startswith("install "):           # an APK dropped on the window
            self.install_apk(ev[len("install "):])
        elif ev.startswith("controls saved "):
            log.info("game controls saved for %s", ev.split()[2])
        elif ev.startswith("location "):         # the Location window, palemu location, mcp
            self.location_command(ev.split()[1:])
        elif ev.startswith("walk "):             # a walk control's keys or stick
            self.location_walk(ev.split()[1:])
        elif ev.startswith("action type "):       # palemu type, or the device this one follows (voice.py)
            self.type_line(ev)
        elif ev.startswith("action key "):
            log.info("sending key %s", ev.split()[2])
            self._async("SendKey", self.iid, dbus.UInt32(int(ev.split()[2])))

    def window_focus(self, focused: bool) -> None:
        """The window got or lost the keyboard focus: eco mode and the sound follow, at once when
        it comes, and once it has stayed away a moment when it goes."""
        self.focused = focused
        if getattr(self, "_focus_timer", None):
            GLib.source_remove(self._focus_timer)
            self._focus_timer = None
        if focused:
            self._focus_settled()
        else:
            self._focus_timer = GLib.timeout_add(FOCUS_SETTLE_MS, self._focus_settled)

    def _focus_settled(self) -> bool:
        self._focus_timer = None
        self.eco_apply()
        self.sound_apply()
        return False

    def _window_rejected(self, secs: str) -> None:
        """The desktop kept rejecting the window: the proxy holds off instead of looping."""
        log.warning("the desktop rejected the window repeatedly; retrying in %s s", secs)
        if not getattr(self, "told_window_error", False):
            self.told_window_error = True
            notify("{} can't show its window".format(Instance.load(self.iid).name),
                   "Your desktop keeps rejecting it. Palemu retries every few minutes; if it "
                   "persists, send the output of: palemu log {}".format(self.iid),
                   "dialog-error-symbolic")

    def _window_closed(self) -> None:
        log.info("window closed")
        if Instance.load(self.iid).get("close_action") == "stop":
            self.confirm_close()
        else:
            self._async("ReportClose", self.iid)

    def open_settings_app(self) -> None:
        open_settings(self.iid)

    def open_macros_app(self) -> None:
        open_tool(self.iid, "macros")

    def open_location_app(self) -> None:
        open_tool(self.iid, "location")

    def restart_from_settings(self) -> None:
        self.confirm_restart("restart", lambda: open_settings(self.iid, restart=True))

    def _save_zoom(self) -> bool:
        self._zoom_timer = None
        self._async("SetConfig", self.iid, dbus.Dictionary({"zoom": self.pending_zoom}, signature="ss"))
        return False

    # -- turning ------------------------------------------------------------------------------

    def watch_rotation(self) -> None:
        """Have the daemon write Android's display rotation to the proxy, so the window turns with it."""
        self._async("WatchRotation", self.iid, dbus.types.UnixFd(self.rotation_w))

    def rotate(self) -> None:
        """Turn the device between portrait and landscape, as an emulator's rotate button does:
        swap its width and height, then restart Android in place (the window stays; the proxy
        learns the new size first). Android lays everything out for the new shape; asking it to
        rotate instead leaves the launcher and most games, which fix their orientation, as they were."""
        inst = Instance.load(self.iid)
        try:
            w, h = int(inst.get("width")), int(inst.get("height"))
        except (TypeError, ValueError):
            w = h = 0
        if not w or not h:
            notify("{} follows your monitor's shape".format(inst.name),
                   "Set a width and height in its settings to turn it.", "dialog-information-symbolic")
            return
        self.confirm_restart("turn", lambda: self._turn(h, w))

    def _turn(self, w: int, h: int) -> None:
        """Give the device its new size, and restart Android in it."""
        log.info("turning #%s to %dx%d", self.iid, w, h)
        if getattr(self, "rec", None):
            self.stop_recording()       # its last part can only be finished while Android runs

        def saved(*_):
            try:
                os.write(self.rotation_w, "size {} {}\n".format(w, h).encode())
            except OSError as e:
                log.warning("rotate: %s", e)
            self._async("Restart", self.iid, timeout=RESTART_TIMEOUT_S)
        self._async("SetConfig", self.iid, dbus.Dictionary({"width": str(w), "height": str(h)}, signature="ss"),
                    ok=saved)
