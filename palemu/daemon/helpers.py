# SPDX-License-Identifier: GPL-3.0-or-later
"""Each running instance's hardware helper (hwhelper.py), and what Android asks of it.

The daemon makes no binder calls itself: a helper process per instance serves Android's IHardware
and reports its requests (suspend, reboot, upgrade) on its stdout, one "plm:<word>" per line.
"""
import subprocess
import threading
import time

from gi.repository import GLib

from .. import paths
from ..instance import ACTIVE, Instance
from .util import log, lxc_state

RESTART_AFTER_S = 10        # a helper that dies sooner than this isn't restarted: it would again
STOP_WAIT_S = 3
CLOSE_GRACE_S = 15          # a suspend this soon after a window close is the close's own


class HelperMixin:
    """Starts, watches and stops the hardware helpers, and acts on what Android asks."""

    def start_helper(self, inst: Instance) -> None:
        self.stop_helper(inst.id)
        p = subprocess.Popen(paths.python_module("palemu.daemon.hwhelper") + [inst.cfg_path],
                             stdout=subprocess.PIPE, stdin=subprocess.DEVNULL, text=True, errors="replace",
                             env=paths.module_env())
        self.helpers[inst.id] = p
        started = time.monotonic()

        def reader():
            for line in p.stdout:
                line = line.strip()
                if line.startswith("plm:"):
                    GLib.idle_add(self.on_hw_event, inst.id, line[len("plm:"):])
                elif line:
                    log.debug("%s hwhelper: %s", inst.id, line)
            p.stdout.close()
            p.wait()
            GLib.idle_add(self._helper_exited, inst.id, p, time.monotonic() - started)
        threading.Thread(target=reader, daemon=True, name="hw-" + inst.id).start()

    def _helper_exited(self, iid: str, p: subprocess.Popen, ran: float) -> bool:
        """A helper that died on its own (stop_helper forgets one first): without it Android's
        suspend and reboot requests go nowhere."""
        if self.helpers.get(iid) is not p:
            return False
        self.helpers.pop(iid, None)     # a worker's stop_helper may have taken it since
        log.warning("%s: hardware helper exited (code %s)", iid, p.returncode)
        # not state(): a helper exits when its container stops, before the watcher sees that
        if ran > RESTART_AFTER_S and (self.transient.get(iid) or lxc_state(iid)) in ACTIVE:
            try:
                self.start_helper(Instance.load(iid))
            except FileNotFoundError:
                pass
        return False

    def stop_helper(self, iid: str) -> None:
        p = self.helpers.pop(iid, None)
        if p and p.poll() is None:
            p.terminate()
            try:
                p.wait(STOP_WAIT_S)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()

    def on_hw_event(self, iid: str, word: str) -> bool:
        if word == "registered":
            log.debug("%s: IHardware service registered", iid)
            return False
        log.info("%s: android requested %s", iid, word)
        if word == "suspend":
            if time.time() - self.last_close.get(iid, 0) < CLOSE_GRACE_S:
                return False  # already handled as a window close
            try:
                inst = Instance.load(iid)
            except FileNotFoundError:
                return False
            self.apply_action(iid, inst.get("idle_action"))
        elif word == "reboot":
            if self.transient.get(iid):
                return False    # already restarting (the watcher saw it stop first), or stopping
            # restarting from now: the watcher, seeing the container stop meanwhile, must not
            # start it a second time (stopped_alone counts only instances with no transient state)
            self.set_transient(iid, "STARTING")
            self.run_logged(iid, lambda: self._restart(iid))
        elif word == "upgrade":
            log.warning("%s: in-Android OTA upgrade refused (images are shared); "
                        "use 'palemu images update'", iid)
        return False
