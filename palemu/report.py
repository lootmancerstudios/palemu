# SPDX-License-Identifier: GPL-3.0-or-later
"""What a problem report needs, as text: for the About dialog, and for `palemu report`, which adds
the host check and the last lines of the logs and writes one file to send."""
import contextlib
import getpass
import io
import os
import platform
import re
import shutil
import socket
import subprocess
import time

from . import __version__, gpu, paths

LOG_LINES = 80
REPORT_FILE = "palemu-report.txt"
HOLDS = ("What this file holds: Palemu's and the system's versions, the graphics cards and drivers, each device's "
         "settings, the host check, and the last lines of Palemu's logs (they can name apps that were opened). "
         "No account names, no passwords, none of your files.")


def details(names: bool = True) -> str:
    """Versions, the desktop, GPUs, and each device's state (names: with the devices' names)."""
    lines = ["Palemu {}".format(__version__)]
    try:
        from .client import Daemon
        d = Daemon()
        info = d.info()
        devices = sorted(d.list(), key=lambda i: int(i["index"]))
    except Exception as e:  # noqa: BLE001  the details are still worth having without the daemon
        info, devices = {}, []
        lines.append("Daemon: not reachable ({})".format(e))
    if info:
        lines.append("Daemon {}, stock Waydroid {}".format(info.get("version", "?"), info.get("stock_version", "?")))
    lines.append("Linux {} {}".format(platform.release(), platform.machine()))
    lines.append("Desktop: {} ({})".format(os.environ.get("XDG_CURRENT_DESKTOP", "unknown"),
                                           os.environ.get("XDG_SESSION_TYPE", "unknown")))
    for g in gpu.gpus():
        lines.append("GPU: {} ({}, {})".format(g.label, g.driver, g.pci))
    if devices:
        lines.append("Devices:")
        for i in devices:
            lines.append("  #{}{}: Android {}, {}, graphics {}, {}x{}@{}".format(
                i["id"], " " + i["name"] if names else "", i.get("android") or "?", i["state"].lower(),
                i.get("gpu", "?"), i.get("width"), i.get("height"), i.get("dpi")))
    if info:
        lines.append("Network: {} on {}".format(info.get("subnet", "?"), info.get("bridge", "?")))
        lines.append("Firewall: " + (info.get("firewall", "").replace("\n", "; ") or "lets devices through"))
        lines.append("Warnings: " + (info.get("warnings") or "none"))
    return "\n".join(lines) + "\n"


def _out(cmd: list, timeout: float = 15) -> str:
    """A command's output, or why there is none."""
    if not shutil.which(cmd[0]):
        return ""
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=timeout,
                           stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as e:
        return "({}: {})\n".format(cmd[0], e)
    return r.stdout if r.stdout.strip() else r.stderr


def _first_line(path: str) -> str:
    try:
        with open(path, errors="replace") as f:
            return f.readline().strip()
    except OSError:
        return ""


def system() -> str:
    """The system's name, and the versions of what draws the picture."""
    lines = []
    try:
        lines.append(platform.freedesktop_os_release().get("PRETTY_NAME", ""))
    except OSError:
        pass
    nvidia = _first_line("/proc/driver/nvidia/version")
    if nvidia:
        lines.append("NVIDIA driver: " + nvidia)
    for cmd in (["dpkg-query", "-W", "-f=${Package} ${Version}\n", "libgl1-mesa-dri", "libdrm2", "waydroid", "lxc"],
                ["pacman", "-Q", "mesa", "libdrm", "waydroid", "lxc"]):
        out = _out(cmd)
        if out and "no packages found" not in out:
            lines += ["Packages:"] + ["  " + line for line in out.splitlines() if line.strip()]
            break
    lines.append("Session: WAYLAND_DISPLAY {}, DISPLAY {}".format(
        "set" if os.environ.get("WAYLAND_DISPLAY") else "not set", "set" if os.environ.get("DISPLAY") else "not set"))
    return "\n".join(line for line in lines if line) + "\n"


def host_check() -> str:
    """What `palemu doctor` prints."""
    from .cli import doctor
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        try:
            doctor.run_checks()
        except Exception as e:  # noqa: BLE001  a check that breaks belongs in the report too
            print("the host check stopped: {}".format(e))
    return out.getvalue()


def _tail(path: str, lines: int = LOG_LINES) -> str:
    try:
        with open(path, errors="replace") as f:
            return "".join(f.readlines()[-lines:])
    except OSError:
        return ""


def logs() -> list:
    """[(title, text)]: the daemon's log, each device's session and window, and setup's."""
    out = []
    cache = paths.user_cache_dir()
    if paths.systemd_booted():
        out.append(("Daemon log", _out(["journalctl", "-u", "palemu", "-n", str(LOG_LINES), "--no-pager", "-o", "short"])))
    else:
        out.append(("Daemon log", _tail(paths.DAEMON_LOG)))
    try:
        from .client import Daemon
        ids = [i["id"] for i in sorted(Daemon().list(), key=lambda i: int(i["index"]))]
    except Exception:  # noqa: BLE001
        ids = []
    for iid in ids:
        if paths.systemd_booted():
            text = _out(["journalctl", "--user", "-u", "palemu-session-{}".format(iid), "-n", str(LOG_LINES),
                         "--no-pager", "-o", "short"])
        else:
            text = _tail(os.path.join(cache, "session-{}.log".format(iid)))
        if text.strip() and "No entries" not in text:
            out.append(("Device #{}: session".format(iid), text))
        window = _tail(os.path.join(cache, "proxy-{}.log".format(iid)), 40)
        if window.strip():
            out.append(("Device #{}: window".format(iid), window))
    setup = _tail(os.path.join(cache, "setup.log"), 120)
    if setup.strip():
        out.append(("Setup's log", setup))
    return out


def scrub(text: str) -> str:
    """Without the user's name, home folder and the computer's name."""
    text = text.replace(os.path.expanduser("~"), "~")
    # as whole words: a user called "ubuntu" isn't taken out of the version 1ubuntu0.1
    for secret, shown in ((socket.gethostname(), "host"), (getpass.getuser(), "user")):
        if secret and len(secret) > 2:
            text = re.sub(r"(?<![A-Za-z0-9]){}(?![A-Za-z0-9])".format(re.escape(secret)), shown, text)
    return text


def build() -> str:
    """The whole report."""
    parts = ["Palemu report, {}".format(time.strftime("%Y-%m-%d %H:%M")), HOLDS, "",
             "== Versions and devices", details(names=False),
             "== System", system(),
             "== Host check (palemu doctor)", host_check()]
    for title, text in logs():
        parts += ["== " + title, text.rstrip("\n") + "\n"]
    return scrub("\n".join(parts))


def write(folder: str = "") -> str:
    """Write the report into folder (the home folder by default); returns its path."""
    path = os.path.join(folder or os.path.expanduser("~"), REPORT_FILE)
    with open(path, "w") as f:
        f.write(build())
    return path
