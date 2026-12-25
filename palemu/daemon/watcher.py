# SPDX-License-Identifier: GPL-3.0-or-later
"""The daemon's background work: watching containers' states, and taking stock at its start.

Every few seconds the watcher looks for containers that stopped on their own (Android powered off,
crashed, or rebooted: a reboot is started again in the same session) and for new stock Waydroid
images to sync. At its start the daemon adopts the containers still running and cleans up after the
rest (reconcile). It also keeps each running device's shared folder in place (sharing.py), and the
Cast relay and its firewall rules in step with the devices allowed to cast (cast.py).
"""
import os
import re
import threading
import time

from gi.repository import GLib

from .. import paths, stock
from ..instance import ACTIVE, ID_RE, Instance, list_ids
from . import binder, cast, container, images, rootfs, stockguard, storage
from .util import active_ids, log, lxc_state, open_file_beneath

TICK_S = 3
SYNC_EVERY = 10             # ticks between checks of stock's images (~30 s)
# persist.sys.boot.reason = "reboot,…" or "shutdown,…" in the persistent_properties protobuf
STOP_REASON_RE = re.compile(rb"\x0a\x17persist\.sys\.boot\.reason\x12[\x01-\x7f](reboot|shutdown)")
STOP_REASON_FRESH_S = 30    # older, and it was a stop before this boot
PERSISTENT_PROPS_MAX = 1 << 20   # Android's own limit for persistent properties is far below
REBOOT_LIMIT, REBOOT_WINDOW = 3, 300.0
CAST_RETRY_S = 60           # after the relay couldn't start (its port taken): try again this much later


class WatcherMixin:
    """The state watcher, the automatic image sync, and the startup reconcile."""

    def watch_states(self) -> None:
        def loop():
            ticks = 0
            while True:
                time.sleep(TICK_S)
                ticks += 1
                self._watch_tick(ticks)
        threading.Thread(target=loop, daemon=True, name="state-watch").start()

    def _watch_tick(self, ticks: int) -> None:
        if ticks % SYNC_EVERY == 1 and not self.syncing.is_set():
            self._maybe_sync()
        try:
            up = active_ids()
            for iid in list_ids():
                try:
                    self._watch_one(iid, up)
                except Exception:  # noqa: BLE001 - the other devices are still watched
                    log.exception("%s: state watcher", iid)
            self._cast_tick(up)
        except Exception:  # noqa: BLE001 - a failed lxc-info (fork under memory pressure) must not end the watcher
            log.exception("state watcher")

    def _watch_one(self, iid: str, up: set) -> None:
        if iid in self.transient or iid in self.stopping_by_us:
            return
        # only the daemon starts containers, and it records their state itself; one lxc-ls
        # for all still corrects a STOPPED recorded from a failed lxc-info
        if self.known.get(iid) == "STOPPED" and iid not in up:
            return
        st = lxc_state(iid)
        # act on where a container lands: a STOPPING caught on the way would hide a
        # RUNNING -> STOPPED (an Android reboot) from _on_observed
        if st not in ACTIVE + ("STOPPED",):
            return
        if self.known.get(iid) != st:
            GLib.idle_add(self._on_observed, iid, st)
        if st == "RUNNING":
            self._share_tick(iid)
        elif st == "STOPPED":
            self.shares.forget(iid)

    def _cast_tick(self, up) -> None:
        """The relay runs while a running device has Cast on, and the firewall lets those devices
        reach the TVs it found: a start, a stop and the setting changed all come round here."""
        devices = set()
        for iid in up:
            try:
                inst = Instance.load(iid)
            except (FileNotFoundError, ValueError):
                continue
            if inst.get("cast") == "on":
                devices.add(self.net.ip_for(inst))
        relay = getattr(self, "cast_relay", None)
        gateway, network = str(self.net.cfg.gateway), str(self.net.cfg.network)
        if relay and (not devices or relay.bridge_addr != gateway):     # none left, or the subnet moved
            relay.stop()
            relay = self.cast_relay = None
        if devices and relay is None and time.monotonic() >= getattr(self, "cast_retry_at", 0):
            relay = cast.CastRelay(gateway, network,
                                   lambda tvs: log.info("cast: TVs on the network: %s", ", ".join(tvs) or "none"))
            try:
                relay.start(devices)
            except OSError as e:
                log.warning("cast: can't listen for TVs (%s); trying again in a minute", e)
                self.cast_retry_at = time.monotonic() + CAST_RETRY_S
                relay = None
            self.cast_relay = relay
        elif relay:
            relay.set_devices(devices)
        self.net.set_cast(devices if relay else (), relay.found() if relay else ())

    def _share_tick(self, iid: str) -> None:
        """Put the device's shared folder where its setting says, if it isn't (sharing.py): after
        boot, after Android set its storage up again, after the setting changed."""
        try:
            inst = Instance.load(iid)
        except (FileNotFoundError, ValueError):
            return
        if self.shares.due(inst):
            threading.Thread(target=self.shares.apply, args=(inst,), daemon=True, name="share-" + iid).start()

    def _on_observed(self, iid: str, st: str) -> bool:
        """A state the watcher saw change, on the main loop."""
        if iid not in list_ids():
            self.known.pop(iid, None)
            return False
        prev = self.known.get(iid)
        self.known[iid] = st
        stopped_alone = st == "STOPPED" and prev in ACTIVE and iid not in self.transient
        reason = self._stop_reason(iid) if stopped_alone else ""
        if reason == "reboot" and self._reboot_allowed(iid):
            log.info("%s: android rebooted, starting it again", iid)
            self.set_transient(iid, "STARTING")     # and Android's own reboot request no second time
            self.run_logged(iid, lambda: self._restart(iid))
            return False   # no STOPPED: the session would quit and take the instance down with it
        if stopped_alone:
            log.info("%s: container stopped on its own (%s), cleaning up", iid, reason or "no reason given")
            if iid in self.sessions and reason != "shutdown":   # turned off inside Android: as asked
                self.InstanceFailed(iid, "loop" if reason else "crash", "")
            # by the time the lock is ours, the owner may have started it again
            self.run_logged(iid, lambda: lxc_state(iid) == "STOPPED" and self._stop(iid))
        self.StateChanged(iid, st)
        return False

    # -- Android's reboots --------------------------------------------------------------------

    def _stop_reason(self, iid: str) -> str:
        """Why Android stopped, with a session waiting for it: "reboot", "shutdown", or "" when it
        gave no reason (it crashed). Its init lacks CAP_SYS_BOOT, so it exits on a reboot as on a
        power off; the reason stays in its persistent properties (bootstat clears it on the next
        boot). Only a fresh one counts: an instance that dies early in boot then can't restart
        forever on a stale reason."""
        if iid not in self.sessions:
            return ""
        # Android writes this file: no links followed, only a regular file opened (a FIFO would
        # block the main loop), and a huge one isn't read whole
        try:
            f = open_file_beneath(Instance.load(iid).data_dir, "property/persistent_properties")
        except (OSError, ValueError):
            return ""
        with f:
            # a time in the future (Android may set any) would keep a reason fresh for good
            if not -1 <= time.time() - os.fstat(f.fileno()).st_mtime <= STOP_REASON_FRESH_S:
                return ""
            m = STOP_REASON_RE.search(f.read(PERSISTENT_PROPS_MAX))
            return m.group(1).decode() if m else ""

    def _reboot_allowed(self, iid: str) -> bool:
        """Android reboots on request (an update, a setting) and after some crashes. One that
        reboots REBOOT_LIMIT times in REBOOT_WINDOW s is in a loop: it stays stopped instead."""
        now = time.monotonic()
        times = [t for t in self.reboots.get(iid, []) if now - t < REBOOT_WINDOW] + [now]
        self.reboots[iid] = times
        if len(times) > REBOOT_LIMIT:
            log.warning("%s: android rebooted %d times in %d s; leaving it stopped", iid, len(times), REBOOT_WINDOW)
            self.reboots.pop(iid, None)
            return False
        return True

    # -- stock Waydroid's images --------------------------------------------------------------

    def _maybe_sync(self) -> None:
        try:
            stock_id = images.stock_image_id()
            # a failed sync (no space, a bad image) would copy GBs again every 30 s: retry when
            # stock's images change, or on `images update`
            if stock_id != self.sync_failed and images.stock_is_newer() and not images.stock_busy():
                # in a thread of its own: copying GBs takes minutes, and the watcher must still see
                # instances stop and reboot meanwhile
                self.syncing.set()
                threading.Thread(target=self._auto_sync, args=(stock_id,), daemon=True, name="image-sync").start()
        except Exception as e:  # noqa: BLE001 - the watcher must keep running
            log.warning("checking stock Waydroid's images: %s", e)

    def _auto_sync(self, stock_id: str) -> None:
        try:
            log.info("stock Waydroid images changed, syncing the image store")
            images.ensure_synced(self.images_in_use)
            self.sync_failed = None
            log.info("image store now at %s", images.current_id())
        except Exception as e:  # noqa: BLE001
            self.sync_failed = stock_id
            log.warning("automatic image sync failed: %s", e)
        finally:
            self.syncing.clear()

    # -- the daemon's start -------------------------------------------------------------------

    def reconcile(self) -> None:
        """Take stock at the daemon's start: adopt running containers, clean up after stopped ones,
        remove clones that never finished, and bring the bridge up or down to match."""
        try:
            binder.ensure_binderfs(stock.make_args(paths.STATE_DIR, paths.STATE_DIR + "/none.cfg"))
        except Exception as e:  # noqa: BLE001
            log.warning("binder setup: %s", e)
        self._finish_deletions()
        active = False
        whole = {inst.id: inst for inst in self.all_instances()}
        for iid in list_ids():
            try:
                if iid in whole:
                    active = self._reconcile_one(whole[iid]) or active
                    continue
            except Exception:  # noqa: BLE001 - the daemon must come up for the other devices
                log.exception("%s: taking stock of it failed", iid)
            active = lxc_state(iid) != "STOPPED" or active      # it may be running: keep the network
        try:
            if active:
                self.net.ensure_up(self.hosts())
            else:
                self.net.ensure_down()
        except Exception as e:  # noqa: BLE001
            log.error("network: %s", e)
        self.refresh_names()

    def _finish_deletions(self) -> None:
        """Remove what is left of devices whose deletion was cut short (storage.delete_mark). A
        folder without an instance.cfg and without that mark is only told of: it may hold someone's
        data. An empty one (a create the disk had no room for) goes, and frees its number."""
        names = os.listdir(paths.INSTANCES_DIR)
        for iid in sorted({n[:-len(storage.DELETE_MARK)] if n.endswith(storage.DELETE_MARK) else n for n in names}):
            d = os.path.join(paths.INSTANCES_DIR, iid)
            try:
                if not ID_RE.fullmatch(iid):
                    continue
                if os.path.exists(storage.delete_mark(iid)):
                    log.warning("%s: finishing its deletion", iid)
                    storage.delete_instance_files(Instance(iid))
                elif os.path.isdir(d) and not os.listdir(d):
                    os.rmdir(d)
                elif os.path.isdir(d) and not os.path.isfile(os.path.join(d, "instance.cfg")):
                    log.warning("%s has no instance.cfg: it isn't a device any more, but its files are left alone", d)
            except Exception as e:  # noqa: BLE001 - tried again at the next start
                log.error("%s: %s", iid, e)

    def _reconcile_one(self, inst: Instance) -> bool:
        """Adopt or clean up one instance; True if its container may be running."""
        if inst.cfg["instance"].get("incomplete") == "true":
            log.warning("%s: removing it: its clone didn't finish", inst.id)
            storage.delete_instance_files(inst)
            return False
        st = lxc_state(inst.id)
        if st == "UNKNOWN":
            # neither adopted nor cleaned up: the watcher settles it once lxc-info answers
            log.warning("%s: can't read its container's state", inst.id)
            return True       # keep the network: it may be running
        self.known[inst.id] = st
        if st in ACTIVE:
            log.info("%s: adopting running container", inst.id)
            self.start_helper(inst)
            if container.boot_pending(inst):        # what follows its boot went with the old daemon
                container.follow_boot(inst)
                self._after_start(inst)
            if inst.index == 0 and not paths.systemd_booted():
                try:
                    stockguard.hold_stock()      # the old daemon's hold went with it
                except Exception as e:  # noqa: BLE001
                    log.warning("%s: stock Waydroid isn't held back: %s", inst.id, e)
        else:
            container.cleanup(inst)
        try:
            rootfs.guard_data(inst)
        except OSError as e:
            log.warning("%s: data isn't guarded (nosuid,nodev): %s", inst.id, e)
        return st in ACTIVE
