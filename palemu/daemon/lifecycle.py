# SPDX-License-Identifier: GPL-3.0-or-later
"""Starting, stopping, restarting and freezing instances, and the sessions that run them.

Each runs in a worker thread with the instance's lock held (core.run_async). A start belongs to the
session that asked for it: when that session's bus name goes away, the instance stops.
"""
import os
import threading
import time

import dbus
from gi.repository import GLib

from .. import catalog, paths
from ..instance import ACTIVE, Instance, list_ids
from . import container, cpus, storage
from .errors import Error
from .util import active_ids, adb_disconnect, log, lxc_state

ID_RESET_DELAY_S = 5        # after boot, before the identity reset: Android's services settle


class LifecycleMixin:
    """Starts, stops, restarts and freezes; sessions; the bridge's lifetime."""

    def apply_action(self, iid: str, action: str) -> None:
        """A device's close_action or idle_action: "stop", "freeze" or "none"."""
        if action == "stop":
            self.run_logged(iid, lambda: self._stop(iid))
        elif action == "freeze":
            self.run_logged(iid, lambda: self._freeze(iid))

    def cpus_busy(self, iid: str) -> list:
        """The other instances' (cpus limit, pinned CPUs), for iid's pick: called under
        cpus.pin_lock right before iid's pick is written. A starting instance counts once its pick
        is written (until then its config holds its last run's pin), a stopping or deleting one no
        longer does."""
        up = active_ids()
        self.picked.add(iid)
        return [(i.get("cpus"), cpus.pinned_cpus(i)) for i in self.all_instances()
                if i.id != iid and (i.id in self.picked or i.id in up and i.id not in self.transient)]

    # -- starting -----------------------------------------------------------------------------

    def _start(self, iid: str, uid: int, session: dict, sender: str) -> None:
        inst = Instance.load(iid)
        st = lxc_state(iid)
        if st == "UNKNOWN":
            raise Error("can't tell whether instance #{} is running; try again".format(iid), "Busy")
        if st in ACTIVE:
            self._rejoin(inst, uid, session, sender)
            return
        if os.path.exists(storage.delete_mark(iid)):
            raise Error("instance #{} is half deleted: delete it again".format(iid), "Busy")
        self.set_transient(iid, "STARTING")
        try:
            container.start(inst, self.net, self.hosts(), session, uid, self.images_in_use,
                            lambda: self.cpus_busy(iid))
            inst = Instance.load(iid)
            self.start_helper(inst)
            GLib.idle_add(self._attach_session, iid, uid, session, sender)
        except Exception:
            # the bridge goes unless another instance (or this one, should it be up) uses it
            self.transient.pop(iid, None)
            self._maybe_network_down()
            raise
        finally:
            self.set_transient(iid, None)
            self.picked.discard(iid)
        self._after_start(inst)

    def _rejoin(self, inst: Instance, uid: int, session: dict, sender: str) -> None:
        """A start of a running instance: a session again after a daemon restart, or a second one."""
        cur = self.sessions.get(inst.id)
        if cur and cur["sender"] != sender and self._name_alive(cur["sender"]):
            raise Error("instance #{} is already running in another session".format(inst.id), "Busy")
        GLib.idle_add(self._attach_session, inst.id, uid, session, sender)
        if inst.id not in self.helpers:
            self.start_helper(inst)

    def _after_start(self, inst: Instance) -> None:
        """What waits for Android to boot: a clone's identity reset, marking a new device set up."""
        if inst.cfg["instance"].get("pending_id_reset") == "true":
            threading.Thread(target=self._finish_id_reset, args=(inst.id,), daemon=True).start()
        if inst.index and catalog.get(inst.get("android"), "provision") and \
                inst.cfg["instance"].get("set_up") != "true":
            threading.Thread(target=self._finish_setup, args=(inst.id,), daemon=True).start()

    def _finish_setup(self, iid: str) -> None:
        try:
            if not container.wait_boot(Instance.load(iid)):
                return
            with self.locks[iid]:
                inst = Instance.load(iid)
                if inst.cfg["instance"].get("set_up") == "true":
                    return              # a wait from before a restart got there first
                container.finish_setup(inst)
                inst.cfg["instance"]["set_up"] = "true"
                inst.save()
            log.info("%s: marked as set up", iid)
        except Exception:  # noqa: BLE001
            log.exception("%s: marking the device set up failed", iid)

    def _finish_id_reset(self, iid: str) -> None:
        try:
            inst = Instance.load(iid)
            if not container.wait_boot(inst):
                return
            time.sleep(ID_RESET_DELAY_S)
            with self.locks[iid]:
                if Instance.load(iid).cfg["instance"].get("pending_id_reset") != "true":
                    return              # a wait from before a restart got there first
                res = storage.reset_ids_online(iid)
                inst = Instance.load(iid)
                inst.cfg["instance"]["pending_id_reset"] = "false"
                inst.save()
            log.info("%s: identity reset: %s", iid, "; ".join(res))
            GLib.idle_add(lambda: (self.ConfigChanged(iid), False)[1])
        except Exception:  # noqa: BLE001
            log.exception("%s: identity reset failed", iid)

    # -- sessions -----------------------------------------------------------------------------

    def _name_alive(self, name: str) -> bool:
        try:
            return bool(self.dbus_info.NameHasOwner(name))
        except dbus.DBusException:
            return False

    def _attach_session(self, iid: str, uid: int, session: dict, sender: str) -> bool:
        old = self.sessions.pop(iid, None)
        if old and old.get("watch"):
            old["watch"].cancel()

        def owner_changed(new_owner):
            if not new_owner and self.sessions.get(iid, {}).get("sender") == sender:
                log.info("%s: session went away, stopping instance", iid)
                self._drop_session(iid)     # also ends this watch: a match rule each otherwise
                self.run_logged(iid, lambda: self._stop(iid))
        watch = self.bus.watch_name_owner(sender, owner_changed)
        self.sessions[iid] = {"sender": sender, "uid": uid, "session": session, "watch": watch}
        return False

    def _drop_session(self, iid: str) -> bool:
        s = self.sessions.pop(iid, None)
        if s and s.get("watch"):
            s["watch"].cancel()
        return False

    # -- stopping, restarting, freezing -------------------------------------------------------

    def _stop(self, iid: str) -> None:
        inst = Instance.load(iid)
        self._close_key_fd(iid)
        self.set_transient(iid, "STOPPING")
        self.stopping_by_us.add(iid)
        if iid in self.names:
            adb_disconnect("{}:{}".format(self.names[iid], paths.ADB_PORT))
        try:
            self.stop_helper(iid)
            container.stop(inst)
        finally:
            self.stopping_by_us.discard(iid)
            self.set_transient(iid, None)
            GLib.idle_add(self._drop_session, iid)
            self._maybe_network_down()

    def _maybe_network_down(self, exclude=None) -> None:
        """Take the bridge down once no instance uses it (or may: UNKNOWN counts as up)."""
        def unused():
            return not any(i != exclude and (self.transient.get(i) == "STARTING"
                                             or lxc_state(i) in ACTIVE + ("UNKNOWN",))
                           for i in list_ids())
        self.net.ensure_down(unused)

    def _restart(self, iid: str) -> None:
        """Android again in the same session, its window kept: stop and start, never STOPPED."""
        s = self.sessions.get(iid)
        if not s:
            return self._stop(iid)
        inst = Instance.load(iid)
        self._close_key_fd(iid)               # the old container's FIFO
        self.set_transient(iid, "STARTING")   # the session quits on a STOPPED
        try:
            self.stop_helper(iid)
            container.stop(inst, keep_stock=True)  # #0: stock Waydroid stays paused across the reboot
            session = dict(s["session"], background_start="false")
            try:
                container.start(inst, self.net, self.hosts(), session, s["uid"], self.images_in_use,
                                lambda: self.cpus_busy(iid))
            except Exception:
                container.cleanup(inst)  # #0 didn't come back: give stock Waydroid back
                raise
            self.start_helper(Instance.load(iid))
            # a restart during the first boot ends the waits the start began: begin them again
            self._after_start(Instance.load(iid))
        except Exception as e:
            # before the STOPPED below, on which the session quits
            GLib.idle_add(lambda msg=str(e): (self.InstanceFailed(iid, "again", msg), False)[1])
            raise
        finally:
            self.picked.discard(iid)
            self.set_transient(iid, None)

    def _freeze(self, iid: str) -> None:
        container.freeze(Instance.load(iid))
        GLib.idle_add(self._emit_state, iid)

    def _unfreeze(self, iid: str) -> None:
        container.unfreeze(Instance.load(iid))
        GLib.idle_add(self._emit_state, iid)
