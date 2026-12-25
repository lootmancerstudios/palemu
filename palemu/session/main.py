# SPDX-License-Identifier: GPL-3.0-or-later
"""A device's user session.

Runs as the user (normally in the transient unit palemu-session-<id>): starts the window's proxy,
asks the daemon to start the container with this session's Wayland and PulseAudio sockets, then
hosts the device's Android-side services (clipboard, notifications, user monitor) until it stops.
The session's other jobs are its mixins: nested (Weston on X11), window (the proxy), prompts,
renderer (NVIDIA), apps (app menu entries) and adb.
"""
import logging
import os
import pwd
import shutil
import signal
import subprocess
import threading
import time

import dbus
import dbus.mainloop.glib
from gi.repository import GLib

from .. import paths, syncgroup
from ..client import Daemon, DaemonError, open_trouble
from ..glibcompat import signal_add
from ..instance import Instance
from . import desktop, services
from .adb import AdbMixin
from .apps import AppEntriesMixin
from .eco import EcoMixin
from .location import LocationMixin
from .recording import RecordingMixin
from .sound import SoundMixin
from .nested import NestedMixin
from .prompts import PromptsMixin
from .renderer import RendererMixin
from .shared import SharedMixin
from .voice import VoiceMixin
from .window import RESTART_TIMEOUT_S, WindowMixin

log = logging.getLogger("palemu.session")

# Android is normally up in 10-20 s; a first boot that compiles apps takes a few minutes at most
BOOT_TIMEOUT = 180
BOOT_RESTARTS = 1
DAEMON_CALL_TIMEOUT_S = 120
CHILD_STOP_S = 3


def wayland_socket() -> str:
    """The desktop's Wayland socket."""
    disp = os.environ.get("WAYLAND_DISPLAY") or "wayland-0"
    if os.path.isabs(disp):
        return disp
    xdg = os.environ.get("XDG_RUNTIME_DIR")
    if not xdg:
        raise RuntimeError("XDG_RUNTIME_DIR is not set; start the session from your desktop session")
    return os.path.join(xdg, disp)


def pulse_socket() -> str:
    """PulseAudio's (or PipeWire's) native socket, or "" without one: the device has no sound."""
    base = os.environ.get("PULSE_RUNTIME_PATH") or os.path.join(os.environ.get("XDG_RUNTIME_DIR", ""), "pulse")
    p = os.path.join(base, "native")
    return p if os.path.exists(p) else ""


class Session(NestedMixin, WindowMixin, PromptsMixin, RendererMixin, AppEntriesMixin, AdbMixin, EcoMixin,
              RecordingMixin, LocationMixin, SharedMixin, SoundMixin, VoiceMixin):
    """One device's session, from its start to its stop."""

    def __init__(self, iid: str, background: bool = False):
        self.iid = iid
        self.background = background
        self.focused = False        # the window has keyboard focus (proxy "focus" events)
        self.eco_init()
        self.recording_init()
        self.location_init()
        self.shared_init()
        self.sound_init()
        self.inst = Instance.load(iid)
        self.loop = GLib.MainLoop()
        self.proxy = None
        self.services = []
        self.stopping = False
        self.started = False
        self.failure = None      # (why, detail) for the trouble dialog, once something went wrong
        self.adb_serial = None   # what adb is connected to (or trying): "palemu-<name>:5555"
        self.adb_key = None      # our adb public key, once the adb server is up; "" if unreadable

    def session_dict(self, wl: str) -> dict:
        """What the daemon's Start takes of this session: who we are, and our sockets."""
        pw = pwd.getpwuid(os.getuid())
        return {
            "user_name": pw.pw_name, "user_id": str(os.getuid()), "group_id": str(os.getgid()),
            "pid": str(os.getpid()), "xdg_runtime_dir": os.environ.get("XDG_RUNTIME_DIR", ""),
            "wayland_socket": wl, "pulse_socket": pulse_socket(),
            "background_start": "true" if self.background else "false",
        }

    def _async(self, method: str, *args, ok=None, timeout: float = DAEMON_CALL_TIMEOUT_S) -> None:
        """Call the daemon without waiting; errors go to the log."""
        try:
            getattr(self.daemon.iface, method)(*args, reply_handler=ok or (lambda *a: None),
                                               error_handler=lambda e: log.warning("%s: %s", method, e),
                                               timeout=timeout)
        except dbus.DBusException as e:
            log.warning("%s: %s", method, e)

    # -- running ------------------------------------------------------------------------------

    def run(self) -> None:
        try:
            self._run()
        finally:
            self.cleanup()

    def _run(self) -> None:
        dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
        self.bus = dbus.SystemBus()
        self.daemon = Daemon(self.bus)
        upstream = wayland_socket()
        if not os.path.exists(upstream):
            if not os.environ.get("DISPLAY"):
                raise RuntimeError("Wayland socket {} not found; is a Wayland compositor running?".format(upstream))
            upstream = self.start_nested()
        render = self.daemon.prepare_gpu(self.iid)
        self.warn_software(render["mode"])
        self.copied = self.cpu_buffers(render)
        syncgroup.drop_alone(self.iid)      # a group of this device alone, left from before
        wl = self.start_proxy(upstream, cpu_buffers=self.copied)
        self.window_settings()
        self.sound_apply()
        self._loc_write_state()            # the Location window shows where it was
        desktop.write_launcher(self.iid, self.inst.name)    # rewritten only when it changed (a new icon)
        self.session = self.session_dict(wl)
        if render["mode"] == "nvidia":
            self.session["venus_dir"] = self.start_renderer(render["renderer"])
        self._listen()
        log.info("starting instance %s", self.iid)
        self.daemon.start(self.iid, self.session)
        self.started = True
        self.watch_rotation()
        self.bus.watch_name_owner(paths.DBUS_NAME, self.on_daemon_owner)
        self.register_services()
        self.check_firewall()
        log.info("instance %s is running", self.iid)
        self.boot_restarts = 0
        self.arm_boot_watch()
        self.loop.run()

    def _listen(self) -> None:
        """The daemon's signals this session follows, and the ones that stop it."""
        def receive(handler, name):
            self.bus.add_signal_receiver(handler, signal_name=name, dbus_interface=paths.DBUS_IFACE,
                                         bus_name=paths.DBUS_NAME, path=paths.DBUS_PATH)
        receive(self.on_state, "StateChanged")
        receive(self.on_failed, "InstanceFailed")
        # A rename, or another instance taking or freeing our name, changes our adb name
        for name in ("ConfigChanged", "InstanceAdded", "InstanceRemoved"):
            receive(self.adb_sync, name)
        receive(self.on_config, "ConfigChanged")
        receive(lambda iid: str(iid) == self.iid and self.window_settings(), "ConfigChanged")
        receive(lambda iid: str(iid) == self.iid and self.sound_apply(), "ConfigChanged")
        receive(lambda iid: str(iid) == self.iid and getattr(self, "unlocked", False) and self.shared_watch(),
                "ConfigChanged")
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal_add(sig, self.on_signal)

    def register_services(self) -> None:
        """Android's services the session hosts, registered whenever its service manager appears."""
        from ..stock import load_gbinder
        gbinder = load_gbinder()
        inst = Instance.load(self.iid)   # protocols are known after the start
        w = inst.cfg["waydroid"]
        sm = gbinder.ServiceManager("/dev/" + w["binder"], w["service_manager_protocol"], w["binder_protocol"])
        self.sm = sm
        clip = services.clipboard_service(sm, x11=getattr(self, "weston", None) is not None,
                                          mode=inst.get("clipboard"), focused=lambda: self.focused)
        if clip:
            self.services.append(clip)
        self.services.append(services.Notifications(sm, self.iid, inst.name))
        self.services.append(services.user_monitor_service(sm, self.on_unlocked, self.on_package))
        binders = [getattr(s, "service", s) for s in self.services]
        self.presence = sm.add_presence_handler(lambda: [b.register() for b in binders])

    def on_unlocked(self, uid: int) -> None:
        log.info("Android user %s is ready", uid)
        if shutil.which("adb") and self.adb_key is None:
            threading.Thread(target=self.adb_prepare, daemon=True, name="adb").start()
        self.unlocked = True
        self.location_resume()
        GLib.idle_add(lambda: (self.shared_watch(), False)[1])
        GLib.idle_add(self.queue_app_sync)      # also removes entries left from when the setting was on

    # -- the daemon's news --------------------------------------------------------------------

    def on_state(self, iid, state) -> None:
        if str(iid) == self.iid and str(state) in ("STOPPED", "DELETED") and self.started:
            log.info("instance stopped")
            self.quit()

    def on_failed(self, iid, why, detail) -> None:
        """The device is stopping and nobody asked it to: said once this session has ended."""
        if str(iid) == self.iid and not self.stopping:
            log.error("Android stopped (%s) %s", why, detail)
            self.failure = (str(why), str(detail))

    def on_daemon_owner(self, owner: str) -> None:
        # Called once right away with the current owner; act only on a change
        prev, self.daemon_owner = getattr(self, "daemon_owner", None), owner
        if prev is None or not owner or owner == prev:
            return
        if self.started and not self.stopping:
            log.info("daemon restarted, re-attaching")
            try:
                self.daemon = Daemon(self.bus)
                self.daemon.start(self.iid, self.session)
                self.watch_rotation()
            except DaemonError as e:
                log.error("re-attach failed: %s", e)
                self.failure = ("service", str(e))
                self.quit()

    # -- a boot that never ends ---------------------------------------------------------------

    def arm_boot_watch(self) -> None:
        GLib.timeout_add_seconds(BOOT_TIMEOUT, self.boot_stalled)

    def boot_stalled(self) -> bool:
        """Android never came up. Rarely its display stack hangs at boot and stays hung, which no
        amount of waiting fixes: keep what the proxy saw for diagnosis, then reboot Android once."""
        if getattr(self, "unlocked", False) or not getattr(self, "started", False):
            return False
        log.warning("Android isn't up after %s s", BOOT_TIMEOUT)
        if self.proxy and self.proxy.poll() is None:
            self.proxy.send_signal(signal.SIGUSR1)      # its state, into the proxy's log
        if self.boot_restarts >= BOOT_RESTARTS:
            open_trouble(self.iid, "stuck")
            return False
        self.boot_restarts += 1
        log.warning("restarting Android")
        self._async("Restart", self.iid, timeout=RESTART_TIMEOUT_S)
        self.arm_boot_watch()
        return False

    # -- stopping -----------------------------------------------------------------------------

    def quit(self) -> None:
        if self.loop.is_running():
            self.loop.quit()

    def on_signal(self) -> bool:
        # Stays installed (True): with the default action back, a second SIGTERM during the
        # stop below would kill us before cleanup() ends the proxy and the renderer
        if self.stopping:
            return True
        log.info("stopping")
        self.stopping = True
        try:
            if getattr(self, "rec", None):
                self.stop_recording()   # its last part can only be finished while Android runs
            self.daemon.stop(self.iid)
        except Exception as e:  # noqa: BLE001  whatever it was, this session ends
            log.warning("stop: %s", e)
        self.quit()
        return True

    def cleanup(self) -> None:
        self.voice_close()             # the worker goes with the device, mid-word or not
        self.stopping = True
        if self.rec:
            self.stop_recording()       # Android stopped by itself, or from outside
        self.location_cleanup()
        self.shared_cleanup()
        if getattr(self, "_focus_timer", None):
            GLib.source_remove(self._focus_timer)      # window_focus's wait
            self._focus_timer = None
        self.sound_cleanup()
        syncgroup.drop_alone(self.iid)
        self.stop_renderer()
        if getattr(self, "rotation_w", None) is not None:
            os.close(self.rotation_w)
        for helper in (getattr(self, "confirm", None), getattr(self, "picker", None)):
            if helper and helper.poll() is None:
                helper.terminate()
        for s in self.services:
            try:
                s.close()
            except Exception:  # noqa: BLE001
                pass
        for child in (self.proxy, getattr(self, "weston", None)):
            if child and child.poll() is None:
                child.terminate()
                try:
                    child.wait(CHILD_STOP_S)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()


def main(iid: str, background: bool = False) -> int:
    logging.basicConfig(level=logging.DEBUG if os.environ.get("PALEMU_DEBUG") else logging.INFO,
                        format="%(levelname)s %(message)s")
    failure = None
    try:
        session = Session(iid, background)
        session.run()
        failure = session.failure
    except (DaemonError, RuntimeError, FileNotFoundError) as e:
        log.error("%s", e)
        failure = ("start", str(e))
    except Exception as e:  # noqa: BLE001  whatever it was, the user hears that it didn't start
        log.exception("%s: %s", type(e).__name__, e)
        failure = ("start", "{}: {}".format(type(e).__name__, e))
    if failure:
        open_trouble(iid, *failure)
    if failure and failure[0] == "start":
        time.sleep(0.2)
        return 1
    return 0
