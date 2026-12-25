# SPDX-License-Identifier: GPL-3.0-or-later
"""Client side helpers shared by the CLI, the session and the GUI."""
import os
import re
import shutil
import signal
import subprocess
import time

import dbus
from typing import Optional

from . import paths

LONG_TIMEOUT = 3600
# What D-Bus itself says when the daemon doesn't answer, in our words
NO_SUCH_SERVICE = ("org.freedesktop.DBus.Error.ServiceUnknown", "org.freedesktop.DBus.Error.NameHasNoOwner")
NO_ANSWER = {"org.freedesktop.DBus.Error.NoReply": "Palemu's daemon didn't answer (it may have been restarted, "
                                                   "or still be at work)",
             "org.freedesktop.DBus.Error.Timeout": "Palemu's daemon didn't answer in time",
             "org.freedesktop.DBus.Error.Disconnected": "the connection to the system's D-Bus was lost"}
NO_ANSWER.update(dict.fromkeys(NO_SUCH_SERVICE, "Palemu's daemon isn't running"))


class DaemonError(RuntimeError):
    pass


def daemon_command(action: str) -> Optional[list]:
    """The init's command to start or restart the daemon; None where D-Bus starts it on demand."""
    if paths.systemd_booted():
        return ["systemctl", action, "palemu"]
    if os.path.isfile("/etc/init.d/palemu"):
        return ["rc-service", "palemu", action]
    for d in paths.RUNIT_DIRS:
        if os.path.exists(os.path.join(d, "palemu")):
            return ["sv", action, os.path.join(d, "palemu")]
    return None


def error_text(e: Exception) -> str:
    """What went wrong, in one line: for a D-Bus error, the last line of the daemon's own message
    (without the traceback), or why it said nothing."""
    if isinstance(e, dbus.DBusException) and e.get_dbus_name() in NO_ANSWER:
        return NO_ANSWER[e.get_dbus_name()]
    msg = (e.get_dbus_message() if isinstance(e, dbus.DBusException) else None) or str(e)
    return msg.strip().splitlines()[-1] if msg.strip() else str(e)


def plain(v):
    """D-Bus values as plain strings, lists of them and dicts of them."""
    if isinstance(v, (dbus.Array, list)):
        return [plain(x) for x in v]
    if isinstance(v, (dbus.Dictionary, dict)):
        return {str(k): str(x) for k, x in v.items()}
    return str(v)


class Daemon:
    """Thin wrapper over the system-bus API."""

    def __init__(self, bus: Optional[dbus.Bus] = None):
        self.bus = bus or dbus.SystemBus()
        self._connect()

    def _connect(self) -> None:
        try:
            obj = self.bus.get_object(paths.DBUS_NAME, paths.DBUS_PATH)
        except dbus.DBusException as e:
            raise DaemonError("palemu daemon is not available: {}".format(error_text(e)))
        self.iface = dbus.Interface(obj, paths.DBUS_IFACE)

    def call(self, method: str, *args, timeout: float = LONG_TIMEOUT):
        try:
            try:
                return getattr(self.iface, method)(*args, timeout=timeout)
            except dbus.DBusException as e:
                if e.get_dbus_name() not in NO_SUCH_SERVICE:
                    raise
                # the proxy names the daemon that ran when it was made; an update restarts it.
                # The call reached nobody, so it can go to the new one
                self._connect()
                return getattr(self.iface, method)(*args, timeout=timeout)
        except dbus.DBusException as e:
            raise DaemonError(error_text(e))

    def info(self) -> dict:
        return plain(self.call("GetInfo", timeout=30))

    def set_host_firewall(self, answer: str) -> None:
        """Root only: allow or deny opening the host's own firewall for devices."""
        self.call("SetHostFirewall", answer, timeout=60)

    def list(self) -> list:
        return plain(self.call("List", timeout=60))

    def get(self, iid: str) -> dict:
        return plain(self.call("Get", iid, timeout=60))

    def create(self, opts: dict) -> str:
        """Create (or clone, with opts['clone_from']) an instance; returns its number."""
        return str(self.call("Create", dbus.Dictionary(opts, signature="ss")))

    def resolve(self, ref: str) -> str:
        """Instance number for a reference: a number, 'default'/'0', or a display name."""
        ref = str(ref).strip()
        num = "0" if ref.lower() == "default" else ref.lstrip("#")
        items = self.list()
        if num.isdigit():
            if any(i["id"] == num for i in items):
                return num
            if num == "0":
                return "default"  # the caller's stock Waydroid, while #0 is another user's
            raise DaemonError("no instance #{}".format(num))
        hits = [i for i in items if i["name"].lower() == ref.lower()]
        if len(hits) == 1:
            return hits[0]["id"]
        if not hits:
            raise DaemonError("no instance named '{}'".format(ref))
        raise DaemonError("several instances are named '{}': {}".format(
            ref, ", ".join("#" + i["id"] for i in hits)))

    def delete(self, iid: str) -> None:
        self.call("Delete", iid)

    def set_config(self, iid: str, values: dict) -> None:
        # it waits for what the device is doing: a start that downloads Android, an app's install
        self.call("SetConfig", iid, dbus.Dictionary(values, signature="ss"))

    def prepare_gpu(self, iid: str) -> dict:
        """{"mode", "renderer"}: see the daemon's PrepareGpu (may download NVIDIA's binaries)."""
        return plain(self.call("PrepareGpu", iid))

    def start(self, iid: str, session: dict) -> None:
        self.call("Start", iid, dbus.Dictionary(session, signature="ss"), timeout=300)

    def stop(self, iid: str) -> None:
        self.call("Stop", iid, timeout=300)

    def freeze(self, iid: str) -> None:
        self.call("Freeze", iid, timeout=60)

    def unfreeze(self, iid: str) -> None:
        self.call("Unfreeze", iid, timeout=60)

    def screenshot(self, iid: str) -> bytes:
        """What Android gives as a picture of its screen: a PNG, or nothing while it boots."""
        fd = os.memfd_create("palemu-screenshot", os.MFD_CLOEXEC)
        try:
            self.call("Screenshot", iid, dbus.types.UnixFd(fd), timeout=30)
            os.lseek(fd, 0, os.SEEK_SET)
            png = b""
            while chunk := os.read(fd, 1 << 20):
                png += chunk
            return png
        finally:
            os.close(fd)

    def install_apk(self, iid: str, path: str) -> str:
        with open(path, "rb") as f:
            return str(self.call("InstallApk", iid, dbus.types.UnixFd(f), os.path.basename(path), timeout=900))

    def set_wallpaper(self, iid: str, path: Optional[str]) -> None:
        """path None clears it (sent as an empty file)."""
        import tempfile
        with (open(path, "rb") if path else tempfile.TemporaryFile()) as f:
            self.call("SetWallpaper", iid, dbus.types.UnixFd(f), timeout=60)

    def export_device(self, iid: str, path: str, extras: str) -> int:
        """Save a stopped device into path (created 0600: it holds sign-ins), with the extras
        tar of the user's controls and macros. Written beside it first: a file already at path (an
        earlier save) stays as it was until the new one is complete."""
        part = path + ".part"
        fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            with os.fdopen(fd, "wb") as f, open(extras, "rb") as x:
                size = int(self.call("ExportDevice", iid, dbus.types.UnixFd(f), dbus.types.UnixFd(x),
                                     timeout=LONG_TIMEOUT))
        except BaseException:
            try:
                os.unlink(part)
            except OSError:
                pass
            raise
        os.replace(part, path)
        return size

    def import_device(self, path: str, extras_out: str, opts: dict) -> dict:
        with open(path, "rb") as f, open(extras_out, "wb") as x:
            return plain(self.call("ImportDevice", dbus.types.UnixFd(f), dbus.types.UnixFd(x),
                                        dbus.Dictionary(opts, signature="ss"), timeout=LONG_TIMEOUT))

    def gsf_id(self, iid: str) -> str:
        return str(self.call("GetGsfId", iid, timeout=120))

    def update_images(self) -> str:
        return str(self.call("UpdateImages"))

    def images(self) -> list:
        return plain(self.call("Images", timeout=60))


# -- binder access (CLI only: sync gbinder calls block the whole process) -------

def instance_args(iid: str) -> tuple:
    """Stock's tools' args for the instance, and the instance."""
    from . import stock
    from .instance import Instance
    inst = Instance.load(iid)
    return stock.make_args(inst.dir, inst.cfg_path), inst


def platform_service(iid: str, timeout: float = 60):
    """IPlatform for an instance, or raise. Waits up to timeout for the service."""
    from . import stock
    t = stock.tools()
    import gbinder
    args, inst = instance_args(iid)
    w = inst.cfg["waydroid"]
    deadline = time.time() + timeout
    while time.time() < deadline:
        # A new one each time: without a running GLib main loop libgbinder never notices a
        # service manager that comes up later (and the old one must go first, or its
        # per-device cache hands it back)
        sm = None
        sm = gbinder.ServiceManager("/dev/" + w["binder"], w["service_manager_protocol"], w["binder_protocol"])
        if sm.is_present():
            remote, _ = sm.get_service_sync(t.interfaces.IPlatform.SERVICE_NAME)
            if remote:
                return t.interfaces.IPlatform.IPlatform(remote)
        time.sleep(1)
    raise DaemonError("Android in #{} did not become ready in {}s".format(iid, timeout))


def statusbar_service(iid: str):
    """Android's status bar service, or None while Android's service manager isn't up."""
    from . import stock
    t = stock.tools()
    import gbinder
    _, inst = instance_args(iid)
    w = inst.cfg["waydroid"]
    sm = gbinder.ServiceManager("/dev/" + w["binder"], w["service_manager_protocol"], w["binder_protocol"])
    if not sm.is_present():
        return None
    remote, _ = sm.get_service_sync(t.interfaces.IStatusBarService.SERVICE_NAME)
    return t.interfaces.IStatusBarService.IStatusBarService(remote) if remote else None


# -- sessions (systemd --user transient units) ---------------------------------

def session_unit(iid: str) -> str:
    return "palemu-session-{}.service".format(iid)


def _unit_active(iid: str) -> bool:
    return shutil.which("systemctl") is not None and subprocess.run(
        ["systemctl", "--user", "is-active", "-q", session_unit(iid)], stderr=subprocess.DEVNULL).returncode == 0


def _session_pids(iid: str) -> list:
    """Our processes running #iid's session: without systemd --user they're in no unit."""
    r = subprocess.run(["pgrep", "-u", str(os.getuid()), "-f", "--",
                        r"-m palemu session {}( |$)".format(re.escape(iid))],
                       capture_output=True, text=True)
    return [int(p) for p in r.stdout.split()]


def session_active(iid: str) -> bool:
    return _unit_active(iid) or bool(_session_pids(iid))


def run_unit(name: str, description: str, cmd: list, props=()) -> None:
    """Run cmd as the transient user unit palemu-<name>, so it has a cgroup of its own;
    a detached process without systemd-run. Nothing happens if the unit is already running."""
    unit = "palemu-{}.service".format(name)
    env = {"PYTHONPATH": os.path.dirname(paths.PKG_DIR)}
    if shutil.which("systemd-run"):
        subprocess.run(["systemctl", "--user", "reset-failed", unit], stderr=subprocess.DEVNULL, check=False)
        r = subprocess.run(["systemd-run", "--user", "--unit=" + unit, "--collect", "--description=" + description]
                           + [a for p in props for a in ("-p", p)] + ["--setenv=PYTHONPATH=" + env["PYTHONPATH"]] + cmd,
                           capture_output=True, text=True)
        if r.returncode == 0:
            return
        if "already" in (r.stderr or "").lower() or "exists" in (r.stderr or "").lower():
            return
    # Fallback: detached process
    log_dir = paths.user_cache_dir()
    os.makedirs(log_dir, exist_ok=True)
    full_env = dict(os.environ)
    full_env.update(env)
    with open(os.path.join(log_dir, name + ".log"), "ab") as log:
        subprocess.Popen(cmd, stdout=log, stderr=log, stdin=subprocess.DEVNULL,
                         start_new_session=True, env=full_env)


def start_session(iid: str, background: bool = False) -> None:
    """Start the per-instance session as a transient user unit."""
    cmd = paths.python_module("palemu") + ["session", iid]
    if background:
        cmd.append("--background")
    run_unit("session-" + iid, "palemu session for " + iid, cmd,
             props=("KillSignal=SIGTERM", "TimeoutStopSec=60"))


UNCERTIFIED_URL = "https://www.google.com/android/uncertified"      # registers a device by its GSF ID
DETAIL_MAX = 600            # characters of an error message the trouble dialog shows
SETTINGS_NAME = "com.palemu.Palemu.Settings"     # gui/settings.py's application id


def open_settings(iid: str, restart: bool = False) -> None:
    """Handle the instance window's Settings or Restart button in gui/settings.py."""
    open_tool(iid, "restart" if restart else "open")


def open_tool(iid: str, action: str) -> None:
    """The device toolbar's windows, all in gui/settings.py's process: its settings ("open"), a
    full restart ("restart"), its macros ("macros"), its location ("location").

    It runs in its own unit: restarting stops the session's unit and everything in it.
    """
    def start(*_):
        run_unit("settings-" + iid, "palemu settings for " + iid,
                 paths.python_module("palemu.gui.settings")
                 + (["--" + action] if action != "open" else []) + [iid])
    try:
        bus = dbus.SessionBus()
        if bus.name_has_owner(SETTINGS_NAME):
            # it may be quitting just now: then start it again
            bus.call_async(SETTINGS_NAME, "/" + SETTINGS_NAME.replace(".", "/"), "org.freedesktop.Application",
                           "ActivateAction", "sava{sv}", (action, [iid], {}),
                           lambda: None, start, timeout=5)
            return
    except dbus.DBusException:
        pass
    start()


def open_trouble(iid: str, why: str, detail: str = "") -> None:
    """Tell the user that something went wrong with a device, in a window of its own
    (gui/trouble.py, which has the reasons). In a unit of its own too: the session is ending."""
    # systemd-run fills in $NAME in a command line
    run_unit("trouble-" + iid, "palemu trouble with " + iid,
             paths.python_module("palemu.gui.trouble")
             + ["--id=" + iid, "--why=" + why, "--detail=" + detail.replace("$", "").strip()[:DETAIL_MAX]])


def stop_session(iid: str) -> bool:
    """Stop the device's session, which stops the device; True if there was one."""
    if _unit_active(iid):
        subprocess.run(["systemctl", "--user", "stop", session_unit(iid)], check=False)
        return True
    pids = _session_pids(iid)
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    deadline = time.monotonic() + 60    # it stops its instance first: the unit's TimeoutStopSec
    while pids and _session_pids(iid) and time.monotonic() < deadline:
        time.sleep(0.5)
    return bool(pids)
