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

A file changed on the PC under a name Android has already looked at is the hard part. Android's
storage is the media provider's FUSE filesystem, which lets the kernel cache what files hold and
own their sizes and times (FUSE's writeback cache): the kernel goes on using the size it first saw,
whatever the media provider reports later, so the file reads as its old self, or cut short. Two
things put that right:

- The media provider tells the kernel to forget a file when the file is opened for writing through
  it. So after each scan the files that aren't in Android's storage as they are on the PC are
  opened that way and closed again, with nothing written (refresh): they are then read anew, size
  and all. The kernel can't forget a file an app has open, so after a refresh the folder is looked
  at again, at growing intervals, until all is right.
- From Android 13, a resource overlay in the device's vendor (overlay_sync; its sources are
  scripts/overlay) names the folder in the media provider's
  config_supported_uncached_relative_paths. Files in it are then read without the kernel's cache,
  so what is read is what the file holds now, at once: only its size waits for the refresh.

Android 11's media provider has no such setting: there a changed file is its old self until the
refresh, a few seconds later.
"""
import contextlib
import os
import pwd
import re
import subprocess
import threading
import time
from typing import Optional

from .. import paths, sharedfolder
from ..files import write_atomic
from ..instance import Instance
from .sharemount import LOWER
from .util import CommandError, attach, container_pid, log, open_beneath

PROVIDERS = ("com.android.providers.media.module", "com.google.android.providers.media.module")
APP_IDS = range(10000, 20000)       # Android's apps
STORAGE = "/mnt/pass_through/0/emulated"    # where the media provider reads storage from
FUSE = "/mnt/user/0/emulated"       # and what it serves apps
PACKAGES_MAX = 4 << 20
RETRY_S = 30                        # after a failure
SCAN_EVERY_S = 5
HELPER_TIMEOUT_S = 30
SCAN_TIMEOUT_S = 300
SCAN_TRIES = 3                      # a scan Android refuses (its media provider not up yet) is tried again
SCAN_RETRY_S = 10
UNCACHED_SDK = 33                   # Android 13: the first whose media provider can leave a folder uncached
OVERLAY = "vendor/overlay/" + os.path.basename(paths.SHARED_OVERLAY)    # in a device's root
FILES = "content://media/external/file"
REFRESH_MAX = 200                   # files opened in one go; the rest wait for the next scan
REFRESH_FILE_S = 5                  # at most, for one of them
AGAIN_S = (15, 30, 60, 120, 300)    # after a refresh, the next looks; then every 300 s while a file isn't right
MADE_MODE = "700"                   # what the media provider gives a file it makes
# Open each file (its id, then its path, as arguments) for writing through the media provider,
# with nothing to write: a few at a time, since each is a program of Android's to start. One that
# is gone by now is left alone: the open would make it again, empty. One that goes after that,
# before the open reaches it, is made again all the same, so each file is held open meanwhile
# (as the input of `one`): what is at its path afterwards is the file the open made if it is
# another file than the one held, empty, and has the mode the media provider gives. That one is
# removed; any other file is the PC's and is left as it is.
OPENS = """one() {{
    held=$(stat -L -c %i /proc/self/fd/0) || return
    /system/bin/content write --uri {files}/$1 < /dev/null
    set -- "$2" $(stat -c '%i %s %a' "$2" 2>/dev/null)
    [ $# -eq 4 ] && [ "$2" != "$held" ] && [ "$3 $4" = "0 {mode}" ] && rm -f "$1"
}}
n=0
while [ $# -ge 2 ]; do
    if [ -f "$2" ]; then
        one "$1" "$2" < "$2" &
        n=$((n + 1)); [ $((n % 4)) -eq 0 ] && wait
    fi
    shift 2
done
wait
""".format(files=FILES, mode=MADE_MODE)
# Each file in the folder, as it is and then as Android's storage has it: "SIZE TIME ./PATH" lines
# (the time it last changed), the two lists parted by a "//" line. Before them, "uncached" where
# the overlay is.
STATE = """[ -e /{overlay} ] && echo uncached
cd {lower} && find . -type f -exec stat -c '%s %Y %n' {{}} + 2>/dev/null
echo //
cd {view} && find . -type f -exec stat -c '%s %Y %n' {{}} + 2>/dev/null
""".format(overlay=OVERLAY, lower=LOWER, view=FUSE + "/0/" + sharedfolder.NAME)
ROW = re.compile(r"^Row: \d+ _id=(\d+), _data=(.*)$")


def overlay_sync(inst_dir: str, sdk: int) -> bool:
    """Have the device's own vendor layer hold the overlay that leaves the shared folder uncached
    (from Android 13), or not hold it (before); True if it does. For a start, before the device's
    root is mounted. Whatever the device's shared_folder says: that can change while it runs, and
    the media provider reads the overlay once, at boot."""
    path = os.path.join(inst_dir, "overlay", OVERLAY)
    try:
        if sdk < UNCACHED_SDK:
            with contextlib.suppress(FileNotFoundError):
                os.remove(path)
            return False
        with open(paths.SHARED_OVERLAY, "rb") as f:
            apk = f.read()
        try:
            with open(path, "rb") as f:
                if f.read() == apk:
                    return True
        except FileNotFoundError:
            pass
        os.makedirs(os.path.dirname(path), exist_ok=True)
        os.chmod(os.path.dirname(path), 0o755)
        write_atomic(path, apk, 0o644)
        return True
    except OSError as e:
        log.warning("%s: the shared folder's overlay: %s", os.path.basename(inst_dir), e)
        return False


def stale(state: str) -> list:
    """The files that aren't in Android's storage as they are on the PC (their paths in the
    folder), from what STATE printed: those whose size differs or, where files are cached, whose
    time does. Not the time where they are uncached: what is read is right there anyway, and
    Android's storage has its own idea of the time of a file an app has written to."""
    real, seen = {}, {}
    into = real
    lines = state.splitlines()
    uncached = lines[:1] == ["uncached"]
    for line in lines:
        if line == "//":
            into = seen
            continue
        size, changed, name = (line.split(" ", 2) + ["", ""])[:3]
        if size.isdigit() and changed.isdigit() and name.startswith("./"):
            into[name[2:]] = (int(size), 0 if uncached else int(changed))
    return sorted(name for name, as_seen in seen.items() if real.get(name, as_seen) != as_seen)


def row_ids(rows: str) -> dict:
    """Each indexed file's id by its path, from `content query --projection _id:_data`."""
    found = (ROW.match(line) for line in rows.splitlines())
    return {m.group(2): m.group(1) for m in found if m}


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
        self.waiting = set()    # ids whose next scan is waiting for its turn
        self.refreshing = {}    # id being refreshed -> whether to go round once more
        self.again = {}         # id -> the timer of its next look after a refresh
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
        self.waiting.discard(iid)
        with self.lock:
            timer = self.again.pop(iid, None)
        if timer:
            timer.cancel()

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

    def _shared(self, iid: str) -> bool:
        return bool((self.done.get(iid) or (None, None))[1])

    def scan(self, iid: str, force: bool = False) -> bool:
        """Have Android index what is in the folder now (new files reach galleries and pickers),
        and see the files that changed as they are (refresh). Scans of a device are SCAN_EVERY_S
        apart: one asked for sooner waits its turn, so the last change is always scanned. False
        if the folder isn't shared, or a scan that will see this change is already waiting."""
        if not self._shared(iid):
            return False
        if not force:
            with self.lock:
                if iid in self.waiting:
                    return False
                wait = self.scanned.get(iid, -SCAN_EVERY_S) + SCAN_EVERY_S - time.monotonic()
                if wait > 0:
                    self.waiting.add(iid)
            if wait > 0:
                time.sleep(wait)
                self.waiting.discard(iid)
                if not self._shared(iid):
                    return False
        self.scanned[iid] = time.monotonic()
        ok = self._scan_file(iid)
        if ok is None:
            return False
        self.refresh(iid)
        return ok

    def _scan_file(self, iid: str) -> Optional[bool]:
        """Android's media scan of the folder, tried again SCAN_RETRY_S later when Android refuses
        it: right after a start its media provider may not answer yet. True once done; False if
        Android refused every try; None if the scan couldn't run or the folder is no longer shared."""
        why = ""
        for n in range(SCAN_TRIES):
            if n:
                time.sleep(SCAN_RETRY_S)
                if not self._shared(iid):
                    return None
            try:
                r = attach(iid, ["/system/bin/content", "call", "--uri", "content://media", "--method", "scan_file",
                                 "--arg", sharedfolder.VIEW], check=False, timeout=SCAN_TIMEOUT_S)
            except CommandError as e:
                log.warning("%s: scanning the shared folder: %s", iid, e)
                return None
            if r.returncode == 0:
                return True
            why = (r.stderr or r.stdout).strip()[-200:]
        log.warning("%s: scanning the shared folder: %s", iid, why)
        return False

    def refresh(self, iid: str, look: int = 0) -> None:
        """Have Android's storage see the files in the folder as they are now: those changed on
        the PC since Android first looked at them. One at a time for a device; asked for while
        one runs, it goes round once more.

        A file an app has open stays as it was, also once the app has closed it. So as long as
        a refresh finds something to do, another look follows (the look-th in a row, after
        AGAIN_S); a change in the folder starts from the first again."""
        with self.lock:
            if iid in self.refreshing:
                self.refreshing[iid] = True
                return
            self.refreshing[iid] = False
            timer = self.again.pop(iid, None)
        if timer:
            timer.cancel()
        found = 0
        try:
            again = True
            while again:
                try:
                    found = self._refresh(iid)
                except CommandError as e:
                    found = 0
                    log.warning("%s: the shared folder's changed files: %s", iid, e)
                with self.lock:
                    again, self.refreshing[iid] = self.refreshing[iid], False
        finally:
            with self.lock:
                self.refreshing.pop(iid, None)
                if found and self._shared(iid):
                    timer = threading.Timer(AGAIN_S[min(look, len(AGAIN_S) - 1)], self.refresh, (iid, look + 1))
                    timer.daemon = True
                    self.again[iid] = timer
                    timer.start()

    def _refresh(self, iid: str) -> int:
        """Open each such file for writing through the media provider, and close it. Nothing is
        written (content write copies its input, which is empty, and its "w" doesn't truncate),
        but the media provider has the kernel forget the file, so it is read anew, size and
        all. It opens a file by its entry in the index, hence the ids. Returns how many files
        weren't as they are (one not in the index yet isn't opened: the next look finds it there).

        The open would make a file that isn't there: one deleted on the PC in the moment
        between the look and the open. OPENS takes that file out again."""
        if not self._shared(iid):
            return 0
        names = stale(attach(iid, ["/system/bin/sh", "-c", STATE], check=False, timeout=SCAN_TIMEOUT_S).stdout or "")
        if not names:
            return 0
        rows = attach(iid, ["/system/bin/content", "query", "--uri", FILES, "--projection", "_id:_data", "--where",
                            "_data LIKE '{}/%'".format(sharedfolder.VIEW)], check=False, timeout=SCAN_TIMEOUT_S)
        known = row_ids(rows.stdout or "")
        found = [(known[sharedfolder.VIEW + "/" + name], LOWER + "/" + name) for name in names
                 if sharedfolder.VIEW + "/" + name in known][:REFRESH_MAX]
        if found:
            attach(iid, ["/system/bin/sh", "-c", OPENS, "sh"] + [arg for pair in found for arg in pair], check=False,
                   timeout=30 + REFRESH_FILE_S * len(found))
            log.debug("%s: %d changed file(s) in the shared folder opened", iid, len(found))
        return len(names)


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
