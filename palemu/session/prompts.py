# SPDX-License-Identifier: GPL-3.0-or-later
"""What the session asks and tells the user: small dialogs, installs and screenshots.

Dialogs are small GTK processes of their own (gui/confirm.py, gui/firewall.py, gui/pickapk.py), so
the session itself never loads GTK; their answer is their stdout.
"""
import logging
import os
import shutil
import subprocess
import sys
import time
from typing import Callable, Optional

import dbus
from gi.repository import Gio, GLib

from .. import paths
from ..client import DaemonError
from ..instance import Instance
from .notices import notify

log = logging.getLogger("palemu.session")

INSTALL_TIMEOUT_S = 900
SCREENSHOT_TIMEOUT_S = 60
PKEXEC_CANCELLED = (126, 127)   # authentication dismissed or failed


def _dbus_message(e: Exception) -> str:
    return e.get_dbus_message() if isinstance(e, dbus.DBusException) else str(e)


class PromptsMixin:
    """Dialogs, the firewall offer, APK installs, screenshots."""

    def _ask(self, attr: str, module: str, on_answer: Callable[[str], None], args=(),
             on_error: Optional[Callable[[], None]] = None) -> None:
        """Run a small GTK process (gui/<module>.py) once at a time; on_answer gets its stdout.
        on_error runs instead when the process fails (no display, a missing library)."""
        if getattr(self, attr, None) and getattr(self, attr).poll() is None:
            return                     # already asking
        env = dict(os.environ)
        env["PYTHONPATH"] = os.path.dirname(paths.PKG_DIR) + os.pathsep + env.get("PYTHONPATH", "")
        proc = subprocess.Popen(
            [sys.executable, "-m", "palemu.gui." + module, "--name", Instance.load(self.iid).name] + list(args),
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

    def confirm_close(self) -> None:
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

    def warn_software(self, mode: str) -> None:
        """Picked automatically, drawing on the CPU means no GPU was usable (none found, or NVIDIA's
        driver not loaded): games crawl, and nothing else would say why."""
        if mode not in ("software", "vkms") or self.inst.get("gpu") != "auto":
            return
        log.warning("no usable GPU found: Android draws on the CPU")
        notify("{} is drawing without a GPU".format(self.inst.name),
               "No usable GPU was found, so Android draws on the CPU and games will be slow. "
               "Run 'palemu doctor' to see why.", "dialog-warning-symbolic")

    # -- the host's firewall ------------------------------------------------------------------

    def check_firewall(self) -> None:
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

    def open_firewall(self) -> None:
        """`palemu firewall allow` as root: the daemon takes that answer from root only."""
        try:
            proc = Gio.Subprocess.new(["pkexec", shutil.which("palemu") or "palemu", "firewall", "allow"],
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
            elif status not in PKEXEC_CANCELLED:
                notify("Could not open your firewall", "Run: sudo palemu firewall allow", "dialog-error-symbolic")
        proc.wait_async(None, done)

    # -- files in and out ---------------------------------------------------------------------

    def pick_apk(self) -> None:
        """Toolbar Install APK: pick a file, then hand it to the daemon like `app install`."""
        self._ask("picker", "pickapk", lambda path: path and self.install_apk(path))

    def install_apk(self, path: str) -> None:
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
            msg = _dbus_message(e)
            log.warning("install %s: %s", name, msg)
            notify("Install failed", msg or name, "dialog-error-symbolic")
        try:
            self.daemon.iface.InstallApk(self.iid, dbus.types.UnixFd(f), name, reply_handler=done,
                                         error_handler=failed, timeout=INSTALL_TIMEOUT_S)
        except dbus.DBusException as e:
            failed(e)

    def screenshot(self) -> None:
        """Into ~/Pictures/Palemu/<device name>/Screenshot_<date>-<time>.png."""
        pics = GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_PICTURES) or os.path.expanduser("~/Pictures")
        name = Instance.load(self.iid).name           # reload: the instance may have been renamed
        safe = "".join(c if c.isalnum() or c in "-_ ." else "_" for c in name).strip(" .") or "Instance " + self.iid
        folder = os.path.join(pics, "Palemu", safe)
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
            msg = _dbus_message(e)
            log.warning("screenshot: %s", msg)
            notify("Screenshot failed", msg or "")
        try:
            self.daemon.iface.Screenshot(self.iid, dbus.types.UnixFd(f), reply_handler=done,
                                         error_handler=failed, timeout=SCREENSHOT_TIMEOUT_S)
        except dbus.DBusException as e:
            failed(e)
