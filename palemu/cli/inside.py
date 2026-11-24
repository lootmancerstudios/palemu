# SPDX-License-Identifier: GPL-3.0-or-later
"""Commands inside Android: apps, properties, adb, a root shell, logcat, and the logs."""
import os
import shutil
import signal
import stat
import subprocess
import sys
import time

from .. import paths
from ..client import DaemonError, platform_service
from .common import ACTIVE, BOOT_TIMEOUT_S, SETTINGS_GLOBAL, daemon, die, ensure_running, show_full_ui, wait_booted

ADB_PORT = 5555
WINDOW_LOG_LINES = 400      # a state dump is about this long


# -- apps -------------------------------------------------------------------------------------

def cmd_app(o) -> None:
    d = daemon()
    if o.subaction == "install":
        return _install(d, o)
    if o.subaction == "launch":
        return _launch(d, o)
    if d.get(o.id)["state"] not in ACTIVE:
        die("instance #{} is not running".format(o.id))
    if d.get(o.id)["state"] == "FROZEN":
        d.unfreeze(o.id)
    p = platform_service(o.id)
    if o.subaction == "list":
        for app in p.getAppsInfo() or []:
            print("{:50} {}".format(app["packageName"], app["name"]))
    elif o.subaction == "remove":
        if p.removeApp(o.package) != 0:
            die("failed to remove " + o.package)
    elif o.subaction == "intent":
        p.launchIntent(o.action, o.uri)


def _install(d, o) -> None:
    if not os.path.isfile(o.apk):
        die("no such file: " + o.apk)
    ensure_running(d, o.id, background=True)
    wait_booted(d, o.id)
    try:
        print(d.install_apk(o.id, o.apk))
    except DaemonError as e:
        die(e)


def _launch(d, o) -> None:
    ensure_running(d, o.id)
    wait_booted(d, o.id)            # a launch Android gets before it has booted is lost
    if not getattr(o, "own_window", False):
        # In the instance's full window, with its toolbar: an app in a window of its own loses
        # it, and what it opens of another app (Google's sign-in, a browser) gets no window
        show_full_ui(o.id, timeout=BOOT_TIMEOUT_S)
        platform_service(o.id).launchApp(o.package)
        return
    p = platform_service(o.id, timeout=BOOT_TIMEOUT_S)
    p.setprop("waydroid.active_apps", o.package)
    p.launchApp(o.package)
    multi = p.getprop("persist.waydroid.multi_windows", "false")
    p.settingsPutString(SETTINGS_GLOBAL, "policy_control",
                        "immersive.status=*" if multi == "false" else "immersive.full=*")


def cmd_prop(o) -> None:
    d = daemon()
    if d.get(o.id)["state"] not in ACTIVE:
        die("instance #{} is not running".format(o.id))
    p = platform_service(o.id)
    if o.subaction == "get":
        print(p.getprop(o.key, "") or "")
    else:
        p.setprop(o.key, o.value)


def cmd_adb(o) -> None:
    if not shutil.which("adb"):
        die("adb is not installed")
    ip = daemon().get(o.id)["ip"]
    sub = "connect" if o.subaction == "connect" else "disconnect"
    subprocess.run(["adb", sub, "{}:{}".format(ip, ADB_PORT)])


# -- as root ----------------------------------------------------------------------------------

def root_only(path: str) -> bool:
    """Is path, and every directory above it, writable by root alone?"""
    path = os.path.realpath(path)
    while True:
        st = os.stat(path)
        if st.st_uid != 0 or st.st_mode & 0o022 and not (os.path.isdir(path) and st.st_mode & stat.S_ISVTX):
            return False
        parent = os.path.dirname(path)
        if parent == path:
            return True
        path = parent


def reexec_as_root() -> None:
    """Run this command again as root. Only from an installed copy: code or a Python the user
    can change would run as root next time anyone typed their password."""
    if os.geteuid() == 0:
        return
    code = os.path.dirname(paths.PKG_DIR)
    python = sys.executable if root_only(sys.executable) else "/usr/bin/python3"
    if not root_only(code) or not root_only(python):
        die("this needs root, and runs only from an installed palemu ({} can be changed "
            "without root)".format(code))
    # sudo keeps the current directory: without -P, a palemu/ folder there would run as root
    os.execvp("sudo", ["sudo", "env", "PYTHONDONTWRITEBYTECODE=1", "PYTHONPATH=" + code]
              + paths.python_module("palemu", python) + sys.argv[1:])


def cmd_shell(o, logcat: bool = False) -> None:
    reexec_as_root()
    from ..daemon.util import android_attach_env, lxc_state
    if lxc_state(o.id) == "FROZEN":
        subprocess.run(["lxc-unfreeze", "-P", paths.LXC_PATH, "-n", paths.container_name(o.id)])
    elif lxc_state(o.id) != "RUNNING":
        die("instance #{} is not running".format(o.id))
    cmd = ["lxc-attach", "-P", paths.LXC_PATH, "-n", paths.container_name(o.id), "--clear-env"]
    for k, v in android_attach_env(o.id).items():
        cmd += ["--set-var", "{}={}".format(k, v)]
    argv = (["/system/bin/logcat"] + o.args) if logcat else (o.command or ["/system/bin/sh"])
    sys.exit(_attach(cmd + ["--"] + argv))


def _attach(cmd: list) -> int:
    """Run lxc-attach on our terminal, or, without one, through pipes: it chowns and chmods its
    stdio, so it never gets the caller's files. Our stdout's mode is put back after."""
    try:
        mode = stat.S_IMODE(os.fstat(sys.stdout.fileno()).st_mode)
    except OSError:
        mode = None
    try:
        if sys.stdin.isatty() and sys.stdout.isatty():
            return subprocess.run(cmd).returncode
        p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL if sys.stdin.isatty() else subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        out, err = p.communicate(None if sys.stdin.isatty() else sys.stdin.buffer.read())
        sys.stdout.buffer.write(out)
        sys.stdout.flush()
        sys.stderr.buffer.write(err)
        return p.returncode
    except KeyboardInterrupt:
        return 130
    finally:
        if mode is not None:
            try:
                os.fchmod(sys.stdout.fileno(), mode)
            except OSError:
                pass


# -- logs -------------------------------------------------------------------------------------

def cmd_log(o) -> None:
    if o.id and o.window:
        _window_log(o)
    follow = ["-f"] if o.follow else []
    if not paths.systemd_booted():      # no journal: the session's log (client.run_unit) or the daemon's
        path = os.path.join(paths.user_cache_dir(), "session-{}.log".format(o.id)) if o.id else paths.DAEMON_LOG
        os.execvp("tail", ["tail", "-n", str(o.lines)] + follow + [path])
    if o.id:
        os.execvp("journalctl", ["journalctl", "--user", "-u", "palemu-session-{}".format(o.id),
                                 "-n", str(o.lines)] + follow)
    os.execvp("journalctl", ["journalctl", "-u", "palemu", "-n", str(o.lines)] + follow)


def _window_log(o) -> None:
    """Have the device's proxy dump its state into its log, then show that log."""
    pids = subprocess.run(["pgrep", "-f", "palemu.session.proxy .*--id {} ".format(o.id)],
                          capture_output=True, text=True).stdout.split()
    for pid in pids:
        os.kill(int(pid), signal.SIGUSR1)
    time.sleep(0.5)
    path = os.path.join(paths.user_cache_dir(), "proxy-{}.log".format(o.id))
    if not os.path.exists(path):
        die("no window log for #{} (has it been started?)".format(o.id))
    os.execvp("tail", ["tail", "-n", str(max(o.lines, WINDOW_LOG_LINES)), path])
