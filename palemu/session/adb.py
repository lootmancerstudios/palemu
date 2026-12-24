# SPDX-License-Identifier: GPL-3.0-or-later
"""The device in `adb devices`, as palemu-<name>:5555, its /etc/hosts name.

Once Android's user is unlocked, the session starts the user's adb server, has the daemon trust its
key in Android (as the emulator does: no "Allow USB debugging?" prompt), and connects. A rename, or
another device taking or freeing the name, moves the connection.
"""
import logging
import os
import shutil
import subprocess
import threading
import time
from typing import Optional

from gi.repository import GLib

from ..paths import ADB_PORT

log = logging.getLogger("palemu.session")

ADB_TIMEOUT_S = 30
SERVER_START_TIMEOUT_S = 60
CONNECT_TRIES, CONNECT_EVERY_S = 20, 3    # adbd may come up a little after Android's user unlocks
DAEMON_TIMEOUT_S = 60


class AdbMixin:
    """Keeps an adb connection to the device under its current name."""

    def adb_prepare(self) -> None:
        """In a thread: the adb server's first start creates our key, which takes seconds."""
        home = os.environ.get("ANDROID_USER_HOME") or os.path.expanduser("~/.android")
        key = ""
        try:
            # In a scope of its own: started in this session's unit, the server would be killed
            # with the instance, and every phone and IDE using adb would lose it
            r = None
            if shutil.which("systemd-run"):
                r = subprocess.run(["systemd-run", "--user", "--scope", "--collect", "--quiet", "--",
                                    "adb", "start-server"], stdin=subprocess.DEVNULL, capture_output=True,
                                   timeout=SERVER_START_TIMEOUT_S)
            if r is None or r.returncode != 0:
                subprocess.run(["adb", "start-server"], stdin=subprocess.DEVNULL, capture_output=True,
                               timeout=SERVER_START_TIMEOUT_S)
            with open(os.path.join(home, "adbkey.pub")) as f:
                key = f.read().strip()
        except (OSError, subprocess.TimeoutExpired) as e:
            log.warning("adb key: %s", e)
        GLib.idle_add(self.adb_ready, key)

    def adb_ready(self, key: str) -> bool:
        self.adb_key = key
        self.adb_sync()
        return False

    def adb_sync(self, *_) -> None:
        """Connect under the device's current name (the daemon's adb_host)."""
        if self.adb_key is not None:
            self.daemon.iface.Get(self.iid, reply_handler=self.adb_on_info, timeout=DAEMON_TIMEOUT_S,
                                  error_handler=lambda e: log.warning("adb: %s", e))

    def adb_on_info(self, info: dict) -> None:
        serial = "{}:{}".format(info["adb_host"], ADB_PORT) if info.get("adb_host") else None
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
                                              error_handler=failed, timeout=DAEMON_TIMEOUT_S)
        else:
            connect()

    @staticmethod
    def adb_run(args: list) -> str:
        try:
            r = subprocess.run(["adb"] + args, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                               timeout=ADB_TIMEOUT_S)
            return (r.stdout + r.stderr).strip()
        except (OSError, subprocess.TimeoutExpired) as e:
            return str(e)

    @staticmethod
    def adb_ok(args: list) -> Optional[str]:
        """What an adb command printed, or None when it failed (the device gone, adb missing)."""
        try:
            r = subprocess.run(["adb"] + args, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                               timeout=ADB_TIMEOUT_S)
        except (OSError, subprocess.TimeoutExpired):
            return None
        return r.stdout if r.returncode == 0 else None

    def adb_connect(self, serial: Optional[str]) -> None:
        """In a thread: adbd may come up on its port a little after Android's user unlocks."""
        out = ""
        for _ in range(CONNECT_TRIES):
            if serial != self.adb_serial:   # renamed meanwhile
                return
            out = self.adb_run(["connect", serial])
            if out.startswith(("connected to", "already connected to")):
                log.info("adb: %s", out)
                return
            time.sleep(CONNECT_EVERY_S)
        log.warning("adb connect %s: %s", serial, out)
