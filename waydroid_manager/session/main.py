# SPDX-License-Identifier: GPL-3.0-or-later
"""Per-instance user session.

Runs as the user (normally in the transient unit waydroid-manager-session-<id>):
starts the window-labelling proxy, asks the daemon to start the container
with this session's Wayland/PulseAudio sockets, then hosts the instance's
clipboard/notification/user-monitor services until the instance stops.
"""
import collections
import logging
import os
import pwd
import re
import resource
import shutil
import signal
import subprocess
import sys
import threading
import time

import dbus
import dbus.mainloop.glib
from gi.repository import Gio, GLib

from .. import gpu, paths
from ..client import Daemon, DaemonError, open_settings
from ..instance import Instance
from ..glibcompat import signal_add
from . import desktop, services, x11
from .frame import TOOLBAR_W, title_text

log = logging.getLogger("waydroid-manager.session")


def wayland_socket():
    disp = os.environ.get("WAYLAND_DISPLAY") or "wayland-0"
    if os.path.isabs(disp):
        return disp
    xdg = os.environ.get("XDG_RUNTIME_DIR")
    if not xdg:
        raise RuntimeError("XDG_RUNTIME_DIR is not set; start the session from your desktop session")
    return os.path.join(xdg, disp)


def nested_size(width, height):
    """Size of the Weston window a device opens in on X11: the device's, shrunk to fit 90% of
    the X screen (the proxy fits Android into whatever size it gets). A device matching the
    display (0) gets that 90%, which Android then takes as its size.
    shortcut: on X11 it doesn't follow later screen changes (Weston's output is this window)."""
    try:
        out = subprocess.run(["xdpyinfo"], capture_output=True, text=True, timeout=3).stdout
        sw, sh = (int(v) for v in re.search(r"dimensions:\s+(\d+)x(\d+)", out).groups())
    except (OSError, subprocess.TimeoutExpired, AttributeError):
        return (width, height) if width and height else (1280, 720)
    if not (width and height):
        return int(0.9 * sw), int(0.9 * sh)
    f = min(1.0, 0.9 * sw / width, 0.9 * sh / height)
    return int(width * f), int(height * f)


def weston_argv(socket_name, width, height, log_path):
    # pixman: a remote X server (VNC, ThinLinc) has no GL to give Weston's GL renderer.
    # shortcut: always pixman; try --renderer=gl on a local Xorg with DRI3 if it's too slow.
    return ["weston", "--backend=x11", "--renderer=pixman", "--shell=kiosk", "--idle-time=0",
            "--socket=" + socket_name, "--width={}".format(width), "--height={}".format(height),
            "--log=" + log_path]


def color_scheme():
    try:
        out = subprocess.run(["gsettings", "get", "org.gnome.desktop.interface", "color-scheme"],
                             capture_output=True, text=True, timeout=3).stdout
        return "light" if "light" in out else ("dark" if "dark" in out else "light")
    except (OSError, subprocess.TimeoutExpired):
        return "dark"


# Android is normally up in 10-20 s; a first boot that compiles apps takes a few minutes at most
BOOT_TIMEOUT = 180
BOOT_RESTARTS = 1


def notify(summary, body, icon="camera-photo-symbolic"):
    try:
        n = dbus.Interface(dbus.SessionBus().get_object("org.freedesktop.Notifications",
                                                        "/org/freedesktop/Notifications"),
                           "org.freedesktop.Notifications")
        n.Notify("waydroid-manager", 0, icon, summary, body, [], {}, 4000)
    except dbus.DBusException:
        pass


def pulse_socket():
    base = os.environ.get("PULSE_RUNTIME_PATH") or os.path.join(os.environ.get("XDG_RUNTIME_DIR", ""), "pulse")
    p = os.path.join(base, "native")
    return p if os.path.exists(p) else ""


class Session:
    def __init__(self, iid, background=False):
        self.iid = iid
        self.background = background
        self.focused = False        # the window has keyboard focus (proxy "focus" events)
        self.inst = Instance.load(iid)
        self.loop = GLib.MainLoop()
        self.proxy = None
        self.services = []
        self.stopping = False
        self.started = False
        self.adb_serial = None   # what adb is connected to (or trying): "waydroid-<name>:5555"
        self.adb_key = None      # our adb public key, once the adb server is up; "" if unreadable

    # -- proxy -------------------------------------------------------------------
    def start_nested(self):
        """No Wayland desktop but an X11 one: Weston opens a window on it for the device, and the
        proxy connects to Weston. Closing that window ends Weston, then the proxy, which stops
        the device (on_proxy)."""
        if not shutil.which("weston"):
            raise RuntimeError("this is an X11 desktop: install weston to run devices on it")
        xdg = os.environ.get("XDG_RUNTIME_DIR")
        if not xdg:
            raise RuntimeError("XDG_RUNTIME_DIR is not set; start the session from your desktop session")
        name = "waydroid-manager-{}-weston".format(self.iid)
        sock = os.path.join(xdg, name)
        for stale in (sock, sock + ".lock"):     # of a Weston that died with us: only our unit uses it
            if os.path.exists(stale):
                os.unlink(stale)
        os.makedirs(paths.user_cache_dir(), exist_ok=True)
        log_path = os.path.join(paths.user_cache_dir(), "weston-{}.log".format(self.iid))
        w, h = int(self.inst.get("width")), int(self.inst.get("height"))
        size = nested_size(w + TOOLBAR_W, h) if w and h else nested_size(0, 0)
        try:
            self.x11 = x11.Display()
            known = self.x11.weston_windows()
        except OSError as e:
            log.warning("X11: %s", e)
            self.x11 = known = None
        self.weston = subprocess.Popen(weston_argv(name, *size, log_path), stdin=subprocess.DEVNULL,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.time() + 10
        while time.time() < deadline and self.weston.poll() is None:
            if os.path.exists(sock):
                log.info("X11 desktop: device window is Weston on %s", sock)
                self.xwin = self._weston_window(known)
                return sock
            time.sleep(0.1)
        raise RuntimeError("Weston didn't start on the X11 desktop; see {}".format(log_path))

    def _weston_window(self, known):
        """Our Weston's X11 window, named after the device (Weston calls them all "Weston
        Compositor"): a new one our Weston made, or, when X11 can't tell whose it is (no
        X-Resource), the only new one. None if it can't be told apart."""
        deadline = time.time() + 3
        while self.x11 and time.time() < deadline:
            new = self.x11.weston_windows() - known
            pids = {w: self.x11.window_pid(w) for w in new}
            mine = [w for w, pid in pids.items() if pid == self.weston.pid]
            if not mine and len(new) == 1 and None in pids.values():
                mine = list(new)
            if mine:
                win = mine[0]
                self.x11.set_title(win, title_text(self.inst.name, self.iid))
                return win
            time.sleep(0.1)
        return None

    def report_fullscreen(self, was, deadline):
        """Once the X11 window's fullscreen changed (or not, by the deadline), tell the proxy (it then
        drops or brings back its toolbar), on the pipe that carries Android's rotation (WatchRotation).
        shortcut: read after our own toggles only; one the window manager makes itself (its own
        shortcut) keeps the toolbar until the next toggle; watch PropertyNotify if that matters."""
        now = self.x11.is_fullscreen(self.xwin)
        if now == was and time.monotonic() < deadline:
            return True
        try:
            os.write(self.rotation_w, "fullscreen {}\n".format(int(now)).encode())
        except OSError:
            pass
        return False

    def cpu_buffers(self, render):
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

    def start_proxy(self, upstream, cpu_buffers=""):
        listen = os.path.join(paths.user_runtime_dir(self.iid), "wayland-0")
        env = dict(os.environ)
        env["PYTHONPATH"] = os.path.dirname(paths.PKG_DIR) + os.pathsep + env.get("PYTHONPATH", "")
        inst = self.inst
        android = self.daemon.get(self.iid)["android"]   # #0 follows stock's images, not its config default
        os.makedirs(paths.user_runtime_dir(self.iid), mode=0o700, exist_ok=True)
        # Android's display rotation reaches the proxy on its stdin, written by the daemon (watch_rotation)
        rot_r, self.rotation_w = os.pipe()
        self.proxy = subprocess.Popen(
            [sys.executable, "-m", "waydroid_manager.session.wlproxy", "--listen", listen,
             "--upstream", upstream, "--id", self.iid, "--name", inst.name,
             "--width", inst.get("width"), "--height", inst.get("height"), "--zoom", inst.get("zoom"),
             "--theme", color_scheme(), "--close-action", inst.get("close_action"),
             "--clipboard", inst.get("clipboard"), "--wheel-zoom", inst.get("wheel_zoom")]
            + (["--cpu-buffers", cpu_buffers] if cpu_buffers else [])
            + (["--logical-pointer"] if android == "11" else [])
            + (["--nested"] if getattr(self, "weston", None) is not None else []),
            stdout=subprocess.PIPE, stdin=rot_r, env=env,
            stderr=open(os.path.join(paths.user_runtime_dir(self.iid), "wlproxy.log"), "w")
            if os.environ.get("WDM_PROXY_TRACE") == "1" else None)
        os.close(rot_r)
        # Read events with raw non-blocking reads: a buffered readline() under a
        # GLib fd watch can leave complete lines stuck in Python's buffer
        self.proxy_fd = self.proxy.stdout.fileno()
        self.proxy_buf = b""
        deadline = time.time() + 15
        while b"\n" not in self.proxy_buf and time.time() < deadline:
            chunk = os.read(self.proxy_fd, 4096)
            if not chunk:
                break
            self.proxy_buf += chunk
        line, _, self.proxy_buf = self.proxy_buf.partition(b"\n")
        if line.strip() != b"ready":
            raise RuntimeError("Wayland proxy failed to start")
        os.set_blocking(self.proxy_fd, False)
        GLib.io_add_watch(self.proxy_fd, GLib.PRIORITY_DEFAULT, GLib.IO_IN | GLib.IO_HUP, self.on_proxy)
        if self.proxy_buf:
            GLib.idle_add(lambda: (self._proxy_lines(), False)[1])
        return listen

    def on_proxy(self, fd, cond):
        try:
            chunk = os.read(self.proxy_fd, 65536)
        except BlockingIOError:
            return True
        except OSError:
            chunk = b""
        if not chunk:
            code = self.proxy.poll() if self.proxy else None
            log.warning("Wayland proxy exited (code %s); see ~/.cache/waydroid-manager/wlproxy-%s.log",
                        code, self.iid)
            if not self.stopping and getattr(self, "weston", None) is not None and self.weston.poll() is not None:
                log.info("device window closed")      # its X11 window: Weston, then the proxy, ended
                self.on_signal()
            elif not self.stopping:
                # Without its proxy the instance has no window, and starting it again can't
                # give it one: stop it, so it can be started afresh
                notify("{} stopped".format(Instance.load(self.iid).name),
                       "Its window closed unexpectedly.", "dialog-error-symbolic")
                self.on_signal()
            return False
        self.proxy_buf += chunk
        self._proxy_lines()
        return True

    def _proxy_lines(self):
        while b"\n" in self.proxy_buf:
            line, _, self.proxy_buf = self.proxy_buf.partition(b"\n")
            self.handle_proxy_event(line.decode("utf-8", "replace").strip())

    def handle_proxy_event(self, ev):
        if ev in ("focus 0", "focus 1"):
            self.focused = ev == "focus 1"
        elif ev.startswith("error "):
            # the desktop kept rejecting the window: the proxy holds off instead of looping
            secs = ev.split()[1]
            log.warning("the desktop rejected the window repeatedly; retrying in %s s", secs)
            if not getattr(self, "told_window_error", False):
                self.told_window_error = True
                notify("{} can't show its window".format(Instance.load(self.iid).name),
                       "Your desktop keeps rejecting it. Waydock retries every few minutes; if it "
                       "persists, send the output of: waydroid-manager log {}".format(self.iid),
                       "dialog-error-symbolic")
        elif ev == "close" and self.started:
            log.info("window closed")
            if Instance.load(self.iid).get("close_action") == "stop":
                self.confirm_close()
            else:
                self._async("ReportClose", self.iid)
        elif ev.startswith("zoom "):
            # remember the window size the user picked (debounced)
            self.pending_zoom = ev.split()[1]
            if not getattr(self, "_zoom_timer", None):
                self._zoom_timer = GLib.timeout_add(1000, self._save_zoom)
        elif ev == "action screenshot":
            self.screenshot()
        elif ev == "action install":
            self.pick_apk()
        elif ev == "action settings":
            open_settings(self.iid)
        elif ev == "action restart":
            open_settings(self.iid, restart=True)
        elif ev == "action rotate":
            self.rotate()
        elif ev.startswith("install "):           # an APK dropped on the window
            self.install_apk(ev[len("install "):])
        elif ev == "fullscreen":
            log.info("fullscreen: X11 window %s", getattr(self, "xwin", None))
            if getattr(self, "xwin", None):
                was = self.x11.is_fullscreen(self.xwin)
                self.x11.toggle_fullscreen(self.xwin)
                deadline = time.monotonic() + 2           # the window manager takes its time
                GLib.timeout_add(100, self.report_fullscreen, was, deadline)
        elif ev.startswith("action key "):
            log.info("sending key %s", ev.split()[2])
            self._async("SendKey", self.iid, dbus.UInt32(int(ev.split()[2])))

    def _ask(self, attr, module, on_answer, args=(), on_error=None):
        """Run a small GTK process (gui/<module>.py) once at a time; on_answer gets its stdout.
        on_error runs instead when the process fails (no display, a missing library)."""
        if getattr(self, attr, None) and getattr(self, attr).poll() is None:
            return                     # already asking
        env = dict(os.environ)
        env["PYTHONPATH"] = os.path.dirname(paths.PKG_DIR) + os.pathsep + env.get("PYTHONPATH", "")
        proc = subprocess.Popen(
            [sys.executable, "-m", "waydroid_manager.gui." + module, "--name", Instance.load(self.iid).name]
            + list(args),
            stdout=subprocess.PIPE, stdin=subprocess.DEVNULL, env=env)
        setattr(self, attr, proc)
        out = []

        def readable(fd, _cond):
            chunk = os.read(fd, 4096)
            if chunk:
                out.append(chunk)
                return True
            proc.stdout.close()
            proc.wait()
            if proc.returncode != 0 and on_error:
                log.warning("%s dialog failed (exit %s)", module, proc.returncode)
                on_error()
            else:
                on_answer(b"".join(out).decode("utf-8", "surrogateescape").rstrip("\n"))
            return False
        GLib.io_add_watch(proc.stdout.fileno(), GLib.PRIORITY_DEFAULT, GLib.IO_IN | GLib.IO_HUP, readable)

    def confirm_close(self):
        """Closing the window stops the instance: ask first."""
        def answer(a):
            if a == "stop":
                log.info("stop confirmed")
                self._async("ReportClose", self.iid)

        def no_dialog():
            # the user closed the window: without a dialog to ask in, do what closing does
            log.info("stopping without confirmation")
            self._async("ReportClose", self.iid)
        self._ask("confirm", "confirm", answer, on_error=no_dialog)

    def check_firewall(self):
        """The host's firewall cuts devices off and no admin decided about it yet: offer to open it."""
        try:
            info = self.daemon.info()
        except DaemonError:
            return
        never = os.path.join(paths.user_cache_dir(), "firewall-never-ask")
        if not info.get("firewall") or info.get("firewall_consent") != "ask" or os.path.exists(never):
            return

        def answer(a):
            if a == "allow":
                self.open_firewall()
            elif a == "never":
                os.makedirs(paths.user_cache_dir(), exist_ok=True)
                open(never, "w").close()
        self._ask("firewall_prompt", "firewall", answer, ("--blocked", info["firewall"]))

    def open_firewall(self):
        """`waydroid-manager firewall allow` as root: the daemon takes that answer from root only."""
        try:
            proc = Gio.Subprocess.new(["pkexec", shutil.which("waydroid-manager") or "waydroid-manager",
                                       "firewall", "allow"],
                                      Gio.SubprocessFlags.STDOUT_SILENCE | Gio.SubprocessFlags.STDERR_SILENCE)
        except GLib.Error as e:
            return notify("Could not open your firewall", e.message, "dialog-error-symbolic")

        def done(p, res):
            try:
                p.wait_finish(res)
            except GLib.Error:
                return
            status = p.get_exit_status() if p.get_if_exited() else -1
            if status == 0:
                notify("Devices can reach the network", "Your firewall lets them through now.",
                       "network-wired-symbolic")
            elif status not in (126, 127):      # pkexec: authentication cancelled or failed
                notify("Could not open your firewall", "Run: sudo waydroid-manager firewall allow",
                       "dialog-error-symbolic")
        proc.wait_async(None, done)

    def pick_apk(self):
        """Toolbar Install APK: pick a file, then hand it to the daemon like `app install`."""
        self._ask("picker", "pickapk", lambda path: path and self.install_apk(path))

    def install_apk(self, path):
        name = os.path.basename(path)
        try:
            f = open(path, "rb")
        except OSError as e:
            return notify("Install failed", str(e), "dialog-error-symbolic")
        notify("Installing " + name, "", "package-x-generic-symbolic")

        def done(res):
            f.close()
            log.info("installed %s: %s", name, res)
            notify("Installed " + name, str(res), "package-x-generic-symbolic")

        def failed(e):
            f.close()
            msg = e.get_dbus_message() if isinstance(e, dbus.DBusException) else str(e)
            log.warning("install %s: %s", name, msg)
            notify("Install failed", msg or name, "dialog-error-symbolic")
        try:
            self.daemon.iface.InstallApk(self.iid, dbus.types.UnixFd(f), name, reply_handler=done,
                                         error_handler=failed, timeout=900)
        except dbus.DBusException as e:
            failed(e)

    def _async(self, method, *args, ok=None, timeout=120):
        try:
            getattr(self.daemon.iface, method)(*args, reply_handler=ok or (lambda *a: None),
                                               error_handler=lambda e: log.warning("%s: %s", method, e),
                                               timeout=timeout)
        except dbus.DBusException as e:
            log.warning("%s: %s", method, e)

    def watch_rotation(self):
        """Have the daemon write Android's display rotation to the proxy, so the window turns with it."""
        self._async("WatchRotation", self.iid, dbus.types.UnixFd(self.rotation_w))

    def _save_zoom(self):
        self._zoom_timer = None
        self._async("SetConfig", self.iid, dbus.Dictionary({"zoom": self.pending_zoom}, signature="ss"))
        return False

    def screenshot(self):
        # ~/Pictures/Waydroid/<instance name>/Screenshot_<date>-<time>.png
        pics = GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_PICTURES) or os.path.expanduser("~/Pictures")
        name = Instance.load(self.iid).name           # reload: the instance may have been renamed
        safe = "".join(c if c.isalnum() or c in "-_ ." else "_" for c in name).strip(" .") or "Instance " + self.iid
        folder = os.path.join(pics, "Waydroid", safe)
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, "Screenshot_{}.png".format(time.strftime("%Y%m%d-%H%M%S")))
        f = open(path, "wb")

        def done(*_):
            f.close()
            log.info("screenshot saved to %s", path)
            notify("Screenshot saved", path)

        def failed(e):
            f.close()
            try:
                os.unlink(path)          # don't leave an empty file behind
            except OSError:
                pass
            msg = e.get_dbus_message() if isinstance(e, dbus.DBusException) else str(e)
            log.warning("screenshot: %s", msg)
            notify("Screenshot failed", msg or "")
        try:
            self.daemon.iface.Screenshot(self.iid, dbus.types.UnixFd(f), reply_handler=done,
                                         error_handler=failed, timeout=60)
        except dbus.DBusException as e:
            failed(e)

    # -- lifecycle -----------------------------------------------------------------
    def session_dict(self, wl):
        pw = pwd.getpwuid(os.getuid())
        return {
            "user_name": pw.pw_name, "user_id": str(os.getuid()), "group_id": str(os.getgid()),
            "pid": str(os.getpid()), "xdg_runtime_dir": os.environ.get("XDG_RUNTIME_DIR", ""),
            "wayland_socket": wl, "pulse_socket": pulse_socket(),
            "background_start": "true" if self.background else "false",
        }

    # -- NVIDIA renderer ------------------------------------------------------------
    RENDERER_RESTARTS = 5      # starts within RENDERER_WINDOW seconds before it is given up

    RENDERER_WINDOW = 60

    def start_renderer(self, host):
        """Run the renderer Android's Venus driver talks to (gpu mode nvidia): as us, in its own
        process group, restarted when it dies. Returns its socket's directory."""
        self.renderer_dir = os.path.join(paths.user_runtime_dir(self.iid), "venus")
        os.makedirs(self.renderer_dir, exist_ok=True)
        os.chmod(self.renderer_dir, 0o755)          # Android's apps connect too, as other uids
        self.renderer_host = host
        self.renderer_starts = collections.deque(maxlen=self.RENDERER_RESTARTS)
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)   # inherited: a socket per Android client
        resource.setrlimit(resource.RLIMIT_NOFILE, (max(soft, min(65536, hard)), hard))
        self.spawn_renderer()
        return self.renderer_dir

    def spawn_renderer(self):
        sock = os.path.join(self.renderer_dir, "venus.sock")
        if os.path.lexists(sock):
            os.unlink(sock)
        host = self.renderer_host
        # CPU-readable buffers (screen captures: the task snapshot of every activity switch) come
        # from system memory: SurfaceFlinger rendering into NVIDIA's own LINEAR memory ends in
        # Xid 69 and Android's display restarts (docs/spike-findings.md)
        env = dict(os.environ, RENDER_SERVER_EXEC_PATH=host + "/bin/virgl_render_server",
                   LD_LIBRARY_PATH=host + "/lib", WAYDROID_NVIDIA_CPU_LINEAR="0")
        if getattr(self, "copied", ""):
            # The proxy copies each frame through the GPU (cpu_buffers), so apps can draw into
            # NVIDIA's own block-linear buffers. The renderer's pick for a desktop on another GPU,
            # LINEAR, is one NVIDIA can't render into: every app's EGL surface fails.
            env.setdefault("WAYDROID_NVIDIA_PRESENT", "block-linear")
        os.makedirs(paths.user_cache_dir(), exist_ok=True)
        log_path = os.path.join(paths.user_cache_dir(), "renderer-{}.log".format(self.iid))
        with open(log_path, "ab") as out:
            self.renderer = subprocess.Popen(
                [host + "/bin/virgl_test_server", "--no-virgl", "--venus", "--multi-clients", "--socket-path", sock],
                env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=out, start_new_session=True)
        self.renderer_starts.append(time.monotonic())
        GLib.child_watch_add(GLib.PRIORITY_DEFAULT, self.renderer.pid, self.renderer_exited)
        deadline = time.monotonic() + 10
        while not os.path.exists(sock):           # Android connects as it boots
            if self.renderer.poll() is not None or time.monotonic() > deadline:
                raise RuntimeError("the NVIDIA renderer didn't start; see " + log_path)
            time.sleep(0.05)

    def renderer_exited(self, pid, status):
        if self.stopping or pid != self.renderer.pid:
            return
        starts = self.renderer_starts
        if len(starts) == starts.maxlen and time.monotonic() - starts[0] < self.RENDERER_WINDOW:
            log.error("the NVIDIA renderer keeps exiting; see %s", os.path.join(paths.user_cache_dir(),
                                                                               "renderer-{}.log".format(self.iid)))
            return
        log.warning("the NVIDIA renderer exited (status %s); restarting it", status)
        try:
            self.spawn_renderer()
        except (OSError, RuntimeError) as e:
            log.error("%s", e)

    def stop_renderer(self):
        if getattr(self, "renderer", None):
            try:
                os.killpg(self.renderer.pid, signal.SIGTERM)   # its per-client render servers too
            except ProcessLookupError:
                pass

    def on_state(self, iid, state):
        if str(iid) == self.iid and str(state) in ("STOPPED", "DELETED") and self.started:
            log.info("instance stopped")
            self.quit()

    def on_daemon_owner(self, owner):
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
                self.quit()

    def register_services(self):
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

    def on_unlocked(self, uid):
        log.info("Android user %s is ready", uid)
        if shutil.which("adb") and self.adb_key is None:
            threading.Thread(target=self.adb_prepare, daemon=True, name="adb").start()
        self.unlocked = True
        GLib.idle_add(self.queue_app_sync)      # also removes entries left from when the setting was on

    def on_package(self, mode, pkg, uid):
        if Instance.load(self.iid).getbool("desktop_apps"):
            GLib.idle_add(self.queue_app_sync)

    def on_config(self, iid):
        """App entries follow their setting and the instance's name while it runs."""
        if str(iid) != self.iid or not getattr(self, "unlocked", False):
            return
        inst = Instance.load(self.iid)
        if (inst.getbool("desktop_apps"), inst.name) != getattr(self, "apps_state", None):
            self.queue_app_sync()

    def queue_app_sync(self):
        # One sync once things settle: a Play Store update changes dozens of packages in a row,
        # and each sync blocks this loop while it asks Android
        if not getattr(self, "_apps_timer", None):
            self._apps_timer = GLib.timeout_add_seconds(2, self.sync_app_entries)
        return False

    def sync_app_entries(self):
        self._apps_timer = None
        inst = Instance.load(self.iid)
        self.apps_state = (inst.getbool("desktop_apps"), inst.name)
        try:
            keep = set()
            if self.apps_state[0]:
                from ..client import platform_service
                apps = platform_service(self.iid, timeout=10).getAppsInfo() or []
                icons = os.path.join(inst.data_dir, "icons")
                for app in apps:
                    desktop.write_app_entry(self.iid, inst.name, app, icons)
                    keep.add("waydroid-manager.{}.{}.desktop".format(self.iid, app["packageName"]))
            for p in desktop.app_entries(self.iid):
                if os.path.basename(p) not in keep:
                    os.unlink(p)
        except Exception as e:  # noqa: BLE001
            log.warning("desktop entries: %s", e)
        return False

    def quit(self):
        if self.loop.is_running():
            self.loop.quit()

    def on_signal(self):
        # Stays installed (True): with the default action back, a second SIGTERM during the
        # stop below would kill us before cleanup() ends the proxy and the renderer
        if self.stopping:
            return True
        log.info("stopping")
        self.stopping = True
        try:
            self.daemon.stop(self.iid)
        except DaemonError as e:
            log.warning("stop: %s", e)
        self.quit()
        return True

    def run(self):
        try:
            self._run()
        finally:
            self.cleanup()

    def _run(self):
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
        wl = self.start_proxy(upstream, cpu_buffers=self.copied)
        if not os.path.exists(desktop.launcher_path(self.iid)):
            desktop.write_launcher(self.iid, self.inst.name)
        self.session = self.session_dict(wl)
        if render["mode"] == "nvidia":
            self.session["venus_dir"] = self.start_renderer(render["renderer"])
        self.bus.add_signal_receiver(self.on_state, signal_name="StateChanged", dbus_interface=paths.DBUS_IFACE,
                                     bus_name=paths.DBUS_NAME, path=paths.DBUS_PATH)
        # A rename, or another instance taking or freeing our name, changes our adb name
        for sig in ("ConfigChanged", "InstanceAdded", "InstanceRemoved"):
            self.bus.add_signal_receiver(self.adb_sync, signal_name=sig, dbus_interface=paths.DBUS_IFACE,
                                         bus_name=paths.DBUS_NAME, path=paths.DBUS_PATH)
        self.bus.add_signal_receiver(self.on_config, signal_name="ConfigChanged", dbus_interface=paths.DBUS_IFACE,
                                     bus_name=paths.DBUS_NAME, path=paths.DBUS_PATH)
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal_add(sig, self.on_signal)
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

    def arm_boot_watch(self):
        GLib.timeout_add_seconds(BOOT_TIMEOUT, self.boot_stalled)

    def boot_stalled(self):
        """Android never came up. Rarely its display stack hangs at boot and stays hung, which no
        amount of waiting fixes: keep what the proxy saw for diagnosis, then reboot Android once."""
        if getattr(self, "unlocked", False) or not getattr(self, "started", False):
            return False
        log.warning("Android isn't up after %s s", BOOT_TIMEOUT)
        if self.proxy and self.proxy.poll() is None:
            self.proxy.send_signal(signal.SIGUSR1)      # its state, into the proxy's log
        if self.boot_restarts >= BOOT_RESTARTS:
            notify("{} didn't start".format(Instance.load(self.iid).name),
                   "Android is stuck starting up. Stop it and start it again; if it keeps happening, "
                   "send the output of: waydroid-manager log {}".format(self.iid), "dialog-error-symbolic")
            return False
        self.boot_restarts += 1
        log.warning("restarting Android")
        self._async("Restart", self.iid, timeout=300)       # a start may fetch images: as Start
        self.arm_boot_watch()
        return False

    def warn_software(self, mode):
        """Picked automatically, drawing on the CPU means no GPU was usable (none found, or NVIDIA's
        driver not loaded): games crawl, and nothing else would say why."""
        if mode not in ("software", "vkms") or self.inst.get("gpu") != "auto":
            return
        log.warning("no usable GPU found: Android draws on the CPU")
        notify("{} is drawing without a GPU".format(self.inst.name),
               "No usable GPU was found, so Android draws on the CPU and games will be slow. "
               "Run 'waydroid-manager doctor' to see why.", "dialog-warning-symbolic")

    def rotate(self):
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
        log.info("turning #%s to %dx%d", self.iid, h, w)

        def saved(*_):
            try:
                os.write(self.rotation_w, "size {} {}\n".format(h, w).encode())
            except OSError as e:
                log.warning("rotate: %s", e)
            self._async("Restart", self.iid, timeout=300)
        self._async("SetConfig", self.iid, dbus.Dictionary({"width": str(h), "height": str(w)}, signature="ss"),
                    ok=saved)

    def adb_prepare(self):
        """In a thread: the adb server's first start creates our key, which takes seconds."""
        home = os.environ.get("ANDROID_USER_HOME") or os.path.expanduser("~/.android")
        key = ""
        try:
            # In a scope of its own: started in this session's unit, the server would be killed
            # with the instance, and every phone and IDE using adb would lose it
            r = None
            if shutil.which("systemd-run"):
                r = subprocess.run(["systemd-run", "--user", "--scope", "--collect", "--quiet", "--",
                                    "adb", "start-server"], stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
            if r is None or r.returncode != 0:
                subprocess.run(["adb", "start-server"], stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
            with open(os.path.join(home, "adbkey.pub")) as f:
                key = f.read().strip()
        except (OSError, subprocess.TimeoutExpired) as e:
            log.warning("adb key: %s", e)
        GLib.idle_add(self.adb_ready, key)

    def adb_ready(self, key):
        self.adb_key = key
        self.adb_sync()
        return False

    def adb_sync(self, *_):
        """Show the instance in `adb devices` as waydroid-<name>:5555 (its /etc/hosts name)."""
        if self.adb_key is not None:
            self.daemon.iface.Get(self.iid, reply_handler=self.adb_on_info, timeout=60,
                                  error_handler=lambda e: log.warning("adb: %s", e))

    def adb_on_info(self, info):
        serial = str(info.get("adb_host", "")) + ":5555" if info.get("adb_host") else None
        if serial == self.adb_serial:
            return
        old, self.adb_serial = self.adb_serial, serial
        if old:
            threading.Thread(target=self.adb_run, args=(["disconnect", old],), daemon=True).start()
        if not serial:
            return

        def connect(*_):
            threading.Thread(target=self.adb_connect, args=(serial,), daemon=True, name="adb").start()

        def failed(e):
            log.warning("adb key not authorized: %s", e)
            connect()
        # Trust our adb key in Android first, like the emulator, so there is no "Allow USB debugging?" prompt
        if self.adb_key:
            self.daemon.iface.AuthorizeAdbKey(self.iid, self.adb_key, reply_handler=connect,
                                              error_handler=failed, timeout=60)
        else:
            connect()

    @staticmethod
    def adb_run(args):
        try:
            r = subprocess.run(["adb"] + args, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                               timeout=30)
            return (r.stdout + r.stderr).strip()
        except (OSError, subprocess.TimeoutExpired) as e:
            return str(e)

    def adb_connect(self, serial):
        """In a thread: adbd may come up on 5555 a little after Android's user unlocks."""
        for _ in range(20):
            if serial != self.adb_serial:   # renamed meanwhile
                return
            out = self.adb_run(["connect", serial])
            if out.startswith(("connected to", "already connected to")):
                log.info("adb: %s", out)
                return
            time.sleep(3)
        log.warning("adb connect %s: %s", serial, out)

    def cleanup(self):
        self.stopping = True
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
                    child.wait(3)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()


def main(iid, background=False):
    logging.basicConfig(level=logging.DEBUG if os.environ.get("WAYDROID_MANAGER_DEBUG") else logging.INFO,
                        format="%(levelname)s %(message)s")
    try:
        Session(iid, background).run()
    except (DaemonError, RuntimeError, FileNotFoundError) as e:
        log.error("%s", e)
        time.sleep(0.2)
        return 1
    return 0
