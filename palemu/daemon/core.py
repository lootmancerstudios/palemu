# SPDX-License-Identifier: GPL-3.0-or-later
"""What every part of the daemon's Manager stands on: callers, instances, states, workers.

D-Bus calls arrive on the GLib main loop, which must never wait: anything slow runs in a worker
thread (run_async), under the instance's lock, and its reply goes back through the main loop.
"""
import os
import threading
from typing import Callable, Optional

from gi.repository import GLib

from .. import catalog, gpu, paths
from ..instance import ACTIVE, Instance, list_ids, validate_id
from .errors import Error, not_running
from .util import log, lxc_state



class CoreMixin:
    """Callers and ownership, instance states, and the worker threads."""

    def caller(self, sender: str) -> int:
        return int(self.dbus_info.GetConnectionUnixUser(sender))

    def load(self, iid) -> Instance:
        try:
            iid = "0" if str(iid) == "default" else str(iid)
            return Instance.load(validate_id(iid))
        except (FileNotFoundError, ValueError) as e:
            raise Error(e, "NotFound")

    def check_owner(self, inst: Instance, uid: int) -> None:
        try:
            owner = inst.owner_uid
        except (KeyError, ValueError):      # none recorded: root's alone
            owner = None
        if uid != 0 and uid != owner:
            raise Error("instance #{} belongs to another user".format(inst.id), "AccessDenied")

    def all_instances(self) -> list:
        """Every device whose settings can be read, with an owner. A broken one is left out, so it
        can't take the others down with it; its files and its number stay as they are."""
        out = []
        for iid in list_ids():
            try:
                inst = Instance.load(iid)
                inst.owner_uid          # KeyError: none recorded
            except Exception as e:  # noqa: BLE001
                if self.broken.get(iid) != str(e):      # once: List comes round every few seconds
                    self.broken[iid] = str(e)
                    log.error("skipping broken instance %s: %r", iid, e)
                continue
            self.broken.pop(iid, None)
            out.append(inst)
        return out

    def check_android(self, android: str, settings: dict) -> None:
        """Refuse settings an instance's Android version can't run. A version we don't offer
        (#0's, stock on Android 10 or not synced yet) is checked at start."""
        if android not in catalog.VERSIONS:
            return
        picked = next((g for g in gpu.gpus() if g.pci == settings.get("gpu")), None)
        if picked and picked.driver == "nvidia" and not catalog.get(android, "nvidia"):
            raise Error("Android {} has no NVIDIA build".format(android), "InvalidArgs")
        if settings.get("gpu") == "software" and catalog.get(android, "software", True) is False:
            raise Error("Android {} can't render in software".format(android), "InvalidArgs")

    # -- states -------------------------------------------------------------------------------

    def require_active(self, inst: Instance) -> None:
        """NotRunning unless the instance's Android runs (or is paused)."""
        if lxc_state(inst.id) not in ACTIVE:
            raise not_running(inst.id)

    def state(self, iid: str) -> str:
        """The watcher's view (at most 3 s old): List and Get run on the main loop."""
        return self.transient.get(iid) or self.known.get(iid) or lxc_state(iid)

    def set_transient(self, iid: str, st: Optional[str]) -> None:
        """STARTING, STOPPING, CLONING or DELETING while a worker is at it; None when done."""
        if st:
            self.transient[iid] = st
        else:
            self.transient.pop(iid, None)
        GLib.idle_add(self._emit_state, iid)

    def _emit_state(self, iid: str) -> bool:
        st = self.transient.get(iid) or lxc_state(iid) if os.path.isdir(paths.instance_dir(iid)) else "DELETED"
        if st == "DELETED":
            self.known.pop(iid, None)   # a new instance may take the number
        else:
            self.known[iid] = st
        self.StateChanged(iid, st)
        return False

    # -- workers ------------------------------------------------------------------------------

    def run_async(self, iid: str, fn: Callable, reply: Callable, error: Callable, lock: bool = True,
                  owner: Optional[int] = None) -> None:
        """Run fn in a worker thread, under iid's lock unless lock is False, and hand its result to
        reply (or its error to error) on the main loop. owner: the caller's uid, checked again once
        the lock is ours: the work may wait behind a Delete, and a new instance of another user
        may take the freed number."""
        def guarded():
            if owner is not None:
                self.check_owner(self.load(iid), owner)
            return fn()

        def work():
            try:
                if lock:
                    with self.locks[iid]:
                        res = guarded()
                else:
                    res = guarded()
                GLib.idle_add(lambda: (reply() if res is None else reply(res), False)[1])
            except Exception as e:  # noqa: BLE001
                if not isinstance(e, Error):
                    log.exception("operation on %s failed", iid)
                err = e if isinstance(e, Error) else Error(e)
                GLib.idle_add(lambda: (error(err), False)[1])
        threading.Thread(target=work, daemon=True, name="op-" + str(iid)).start()

    def run_logged(self, iid: str, fn: Callable) -> None:
        """run_async for work nobody waits on: errors go to the log."""
        self.run_async(iid, fn, lambda *a: None, lambda e: log.error("%s", e))
