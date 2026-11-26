# SPDX-License-Identifier: GPL-3.0-or-later
"""The shared folder in each running device (sharedfolder.py): putting it there, and keeping it.

The folder can only be mounted once Android has set its storage up, and Android takes its storage
down and up again when its media provider restarts, which drops the mount. So nothing is written
into the container's configuration: the watcher asks, for each running device, whether its folder
is where its setting says (due), and a worker mounts it, moves it or takes it out (apply) with the
helper (sharemount.py). A setting changed while the device runs is picked up the same way, within
a few seconds, with no restart.

Files put in the folder on the PC are on Android's storage at once, but its apps list files from
an index, so the folder is scanned into it after mounting, and when the session asks (it watches
the folder).

One thing stays wrong: Android's storage keeps a file's size itself once it has seen the file (the
kernel's FUSE writeback cache: the size the media provider reports afterwards is ignored), so a
file changed on the PC under the same name is read with its old size until the device restarts.
Nothing from outside refreshes one file's size short of truncating it through Android, which
could cut a file being written. From Android 13 the media provider can be told not to cache a
folder (its config_supported_uncached_relative_paths), which would take a resource overlay.
"""
import os
import pwd
import subprocess
import threading
import time
from typing import Optional

from .. import paths, sharedfolder
from ..instance import Instance
from .sharemount import LOWER
from .util import attach, container_pid, log, open_beneath

PROVIDERS = ("com.android.providers.media.module", "com.google.android.providers.media.module")
APP_IDS = range(10000, 20000)       # Android's apps
STORAGE = "/mnt/pass_through/0/emulated"    # where the media provider reads storage from
FUSE = "/mnt/user/0/emulated"       # and what it serves apps
PACKAGES_MAX = 4 << 20
RETRY_S = 30                        # after a failure
SCAN_EVERY_S = 5
HELPER_TIMEOUT_S = 30
SCAN_TIMEOUT_S = 300


def provider_uid(data_dir: str) -> Optional[int]:
    """The user id of the device's media provider, from Android's list of packages; None before
    Android's first boot has written it."""
    try:
        fd = open_beneath(data_dir, "system/packages.list", os.O_RDONLY)
        with os.fdopen(fd, "rb") as f:
            lines = f.read(PACKAGES_MAX).decode("ascii", "replace").splitlines()
    except OSError:
        return None
    for line in lines:
        parts = line.split()
        if len(parts) >= 2 and parts[0] in PROVIDERS and parts[1].isdigit() and int(parts[1]) in APP_IDS:
            return int(parts[1])
    return None


def storage_state(mountinfo: str) -> tuple:
    """(Android's storage is up, the shared folder is mounted in it), from the device's mounts."""
    points = {}
    for line in mountinfo.splitlines():
        head, _, tail = line.partition(" - ")
        fields = head.split()
        if len(fields) >= 5 and tail:
            points[fields[4]] = tail.split()[0]
    return STORAGE in points and points.get(FUSE) == "fuse", LOWER in points


def _mounts(pid: int) -> str:
    try:
        with open("/proc/{}/mountinfo".format(pid)) as f:
            return f.read()
    except OSError:
        return ""


class Shares:
    """What is shared into each running device, and why a folder isn't."""

    def __init__(self):
        self.pids = {}          # id -> its container's init
        self.done = {}          # id -> (init pid, folder or None): what was last put in, or taken out
        self.retry = {}         # id -> (folder that failed, monotonic time before which it isn't tried again)
        self.why = {}           # id -> why its folder isn't shared
        self.scanned = {}       # id -> monotonic time of its last scan
        self.busy = set()       # ids a worker is on
        self.lock = threading.Lock()

    def _pid(self, iid: str) -> Optional[int]:
        pid = self.pids.get(iid)
        if pid is None or not os.path.exists("/proc/{}".format(pid)):
            pid = self.pids[iid] = container_pid(iid)
        return pid

    @staticmethod
    def wanted(inst: Instance) -> Optional[str]:
        """The PC folder the device's setting asks for, or None."""
        try:
            home = pwd.getpwuid(inst.owner_uid).pw_dir
        except KeyError:
            return None
        return sharedfolder.folder(inst.get("shared_folder"), home)

    def due(self, inst: Instance) -> bool:
        """Is there something to do for this running device? Cheap: asked on every watcher tick."""
        if inst.id in self.busy:
            return False
        pid = self._pid(inst.id)
        if not pid:
            return False
        up, mounted = storage_state(_mounts(pid))
        if not up:
            return False
        want = self.wanted(inst)
        if want is None:        # once a start even if nothing is mounted: the empty folder it left goes
            return mounted or self.done.get(inst.id) != (pid, None)
        if self.done.get(inst.id) == (pid, want) and mounted:
            return False
        failed, until = self.retry.get(inst.id, (None, 0.0))
        return failed != want or time.monotonic() >= until      # another folder is tried at once

    def status(self, iid: str) -> str:
        """Why the device's folder isn't shared ("" when it is, or isn't meant to be)."""
        return self.why.get(iid, "")

    def forget(self, iid: str) -> None:
        """The device stopped."""
        for d in (self.pids, self.done, self.retry, self.why, self.scanned):
            d.pop(iid, None)

    def apply(self, inst: Instance) -> None:
        """Put the device's folder where its setting says. One at a time for a device."""
        with self.lock:
            if inst.id in self.busy:
                return
            self.busy.add(inst.id)
        try:
            self._apply(inst)
        finally:
            self.busy.discard(inst.id)

    def _apply(self, inst: Instance) -> None:
        iid, pid, want = inst.id, self._pid(inst.id), self.wanted(inst)
        if not pid:
            return
        if want is None:
            _helper("remove", pid)
            self.done[iid], self.why[iid] = (pid, None), ""
            log.info("%s: shared folder taken out", iid)
            return
        android_id = provider_uid(inst.data_dir)
        if android_id is None:
            return self._failed(iid, pid, want, "Android's storage isn't ready yet")
        create = sharedfolder.is_default(inst.get("shared_folder"))
        error = _helper("add", pid, inst.owner_uid, android_id, want, *(["create"] if create else []))
        if error:
            return self._failed(iid, pid, want, error)
        self.done[iid], self.why[iid] = (pid, want), ""
        self.retry.pop(iid, None)
        log.info("%s: sharing %s", iid, want)
        self.scan(iid, force=True)

    def _failed(self, iid: str, pid: int, want: str, why: str) -> None:
        """The folder couldn't be put in: none is, then (not the one before it either), and it is
        tried again in a while."""
        if self.why.get(iid) != why:
            log.warning("%s: shared folder: %s", iid, why)
        if (self.done.get(iid) or (None, None))[1]:
            _helper("remove", pid)
        self.done[iid] = (pid, None)
        self.why[iid] = why
        self.retry[iid] = (want, time.monotonic() + RETRY_S)

    def scan(self, iid: str, force: bool = False) -> bool:
        """Have Android index what is in the folder now (new files reach galleries and pickers).
        False if it isn't shared, or was scanned a moment ago."""
        now = time.monotonic()
        if not (self.done.get(iid) or (None, None))[1]:
            return False
        if not force and now - self.scanned.get(iid, -SCAN_EVERY_S) < SCAN_EVERY_S:
            return False
        self.scanned[iid] = now
        r = attach(iid, ["/system/bin/content", "call", "--uri", "content://media", "--method", "scan_file",
                         "--arg", sharedfolder.VIEW], check=False, timeout=SCAN_TIMEOUT_S)
        if r.returncode != 0:
            log.warning("%s: scanning the shared folder: %s", iid, (r.stderr or r.stdout).strip()[-200:])
        return r.returncode == 0


def _helper(*args) -> str:
    """Run sharemount; "" if it did it, else why not."""
    env = dict(os.environ)
    env["PYTHONPATH"] = os.path.dirname(paths.PKG_DIR) + os.pathsep + env.get("PYTHONPATH", "")
    try:
        r = subprocess.run(paths.python_module("palemu.daemon.sharemount") + [str(a) for a in args],
                           capture_output=True, text=True, errors="replace", env=env, stdin=subprocess.DEVNULL,
                           timeout=HELPER_TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired) as e:
        return "couldn't share the folder: {}".format(e)
    if r.returncode == 0:
        return ""
    lines = [line for line in r.stderr.strip().splitlines() if line.strip()]
    return lines[-1] if lines else "couldn't share the folder"
