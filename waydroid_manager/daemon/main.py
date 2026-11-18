# SPDX-License-Identifier: GPL-3.0-or-later
"""waydroid-manager root daemon: one process managing every instance.

D-Bus API on the system bus (io.github.waydroidmanager.Manager). Long
operations run in worker threads under a per-instance lock; results and
signals are delivered from the GLib main loop. The daemon never makes binder
calls itself (see hwhelper.py).
"""
import collections
import contextlib
import fcntl
import logging
import logging.handlers
import os
import pwd
import re
import shutil
import stat
import subprocess
import sys
import threading
import time

import dbus
import dbus.exceptions
import dbus.mainloop.glib
import dbus.service
from gi.repository import GLib

from .. import __version__, catalog, gpu, paths, stock, stockctl
from ..instance import (ADMIN_SETTINGS, CREATE_ONLY, MAX_PROPS, Instance, SETTINGS, list_ids,
                        validate_adb_key, validate_id, validate_prop, validate_setting)
from ..netconfig import describe_blockers, host_names
from ..registry import allocate_index
from . import container, images, nvidia, storage
from .network import Network, firewall_consent, set_firewall_consent
from .util import active_ids, adb_disconnect, container_pid, log, lxc_state, open_beneath, open_in_container

ERR = "io.github.waydroidmanager.Error"
AID_SYSTEM, AID_SHELL = 1000, 2000   # adb_keys is system:shell 0640, as Android writes it on "Always allow"
ACTIVE = ("RUNNING", "FROZEN")
# persist.sys.boot.reason = "reboot,…" in the persistent_properties protobuf
REBOOT_REASON_RE = re.compile(rb"\x0a\x17persist\.sys\.boot\.reason\x12[\x01-\x7f]reboot")
MAX_PER_USER = 64
ADB_KEYS_MAX = 1 << 20           # a few hundred keys; Android's adbd reads it whole too
PERSISTENT_PROPS_MAX = 1 << 20   # Android's own limit for persistent properties is far below


class Error(dbus.exceptions.DBusException):
    def __init__(self, msg, kind="Failed"):
        super().__init__(str(msg), name=ERR + "." + kind)


def _regular_fd(fd, write):
    """Take a passed file descriptor; it must be a regular file open for reading (or
    writing). Pipes and the like could block a worker thread forever."""
    raw = fd.take()
    try:
        acc = fcntl.fcntl(raw, fcntl.F_GETFL) & os.O_ACCMODE
        if not stat.S_ISREG(os.fstat(raw).st_mode) or acc == (os.O_RDONLY if write else os.O_WRONLY):
            raise Error("expected a regular file opened for {}".format("writing" if write else "reading"),
                        "InvalidArgs")
    except (OSError, Error):
        os.close(raw)
        raise
    return raw


def _s(d):
    return {str(k): str(v) for k, v in d.items()}


def stock_waydroid_cfg():
    """Stock's [waydroid] section without what each instance has its own of."""
    w = dict(stock.load_stock_cfg()["waydroid"])
    for k in ("binder", "vndbinder", "hwbinder", "images_path"):
        w.pop(k, None)
    return w


class Manager(dbus.service.Object):
    def __init__(self, bus):
        super().__init__(bus, paths.DBUS_PATH)
        self.bus = bus
        self.net = Network()
        self.net.on_move = self.refresh_names
        self.locks = collections.defaultdict(threading.Lock)
        self.transient = {}      # id -> STARTING/STOPPING/CLONING/DELETING
        self.picked = set()      # ids starting whose CPUs are picked (see cpus_busy)
        self.known = {}          # id -> last observed state
        self.reboots = {}        # id -> monotonic times of its recent Android reboots
        self.syncing = threading.Event()   # an automatic image sync is running (_auto_sync)
        self.sessions = {}       # id -> dict(sender, pid, uid, watch, session)
        self.helpers = {}        # id -> Popen
        self.last_close = {}
        self.disk = {}           # id -> (bytes used as a string, time measured)
        self.names = {}          # id -> "waydroid-<name>", its /etc/hosts name for adb
        self.names_lock = threading.Lock()   # computing and writing them, from several threads
        self.stopping_by_us = set()
        self.key_fds = {}        # id -> fd of the instance's keyboard FIFO (kept open while running)
        self.key_lock = threading.Lock()     # key_fds: written on the main loop, closed by workers
        self.config_turn = {}    # id -> Event set when its latest SetConfig is done
        self.sync_failed = None  # stock image id whose automatic sync failed
        self.dbus_info = dbus.Interface(bus.get_object("org.freedesktop.DBus", "/org/freedesktop/DBus"),
                                        "org.freedesktop.DBus")

    # -- helpers -------------------------------------------------------------
    def caller(self, sender):
        return int(self.dbus_info.GetConnectionUnixUser(sender))

    def load(self, iid):
        try:
            iid = "0" if str(iid) == "default" else str(iid)
            return Instance.load(validate_id(iid))
        except (FileNotFoundError, ValueError) as e:
            raise Error(e, "NotFound")

    def ensure_stock_instance(self, uid):
        """#0: the caller's stock Waydroid data, run as a managed instance. Its data is
        bind-mounted in place at start, never copied (see container.start)."""
        if uid == 0 or os.path.isfile(os.path.join(paths.instance_dir("0"), "instance.cfg")):
            return
        try:
            os.close(storage.open_stock_data(uid))
        except (OSError, KeyError):
            return  # no stock Waydroid set up for this user (or no such user)
        # ponytail: one #0 owner per host, first user wins; per-user #0 needs a per-user index
        try:
            os.mkdir(paths.instance_dir("0"), 0o700)
        except FileExistsError:
            return
        try:
            inst = Instance.new("0", 0, uid, "", stock_waydroid_cfg(), {})  # image set picked at start
            inst.cfg["instance"]["name"] = "Stock Waydroid"
            inst.save()
            container.ensure_dirs(inst)
        except Exception:  # noqa: BLE001 - List works without #0; the next List tries again
            log.exception("creating #0 failed")
            shutil.rmtree(paths.instance_dir("0"), ignore_errors=True)
            return
        self.refresh_hosts()

    def check_owner(self, inst, uid):
        if uid != 0 and uid != inst.owner_uid:
            raise Error("instance #{} belongs to another user".format(inst.id), "AccessDenied")

    def state(self, iid):
        """The watcher's view (at most 3 s old): List and Get run on the main loop."""
        return self.transient.get(iid) or self.known.get(iid) or lxc_state(iid)

    def all_instances(self):
        out = []
        for iid in list_ids():
            try:
                out.append(Instance.load(iid))
            except Exception as e:  # noqa: BLE001
                log.warning("skipping broken instance %s: %s", iid, e)
        return out

    def hosts(self):
        return [(i.mac, self.net.ip_for(i)) for i in self.all_instances()]

    def refresh_hosts(self):
        """DHCP leases and the /etc/hosts names (adb) for the current instances."""
        self.net.reload_hosts(self.hosts())
        self.refresh_names()

    def refresh_names(self):
        # Load the instances under the lock: a thread with an older list can't write after a newer one
        with self.names_lock:
            insts = self.all_instances()
            self.names = host_names([(i.id, i.name) for i in insts])
            self.net.write_names([(self.net.ip_for(i), self.names[i.id]) for i in insts])

    def images_in_use(self):
        """(image set, Android version) of every instance, for the store's gc: #0 runs stock's
        images (the current set), any other switches to the newest of its version at its next start."""
        return [(i.image_id, i.get("android") if i.index else "") for i in self.all_instances()]

    def check_android(self, android, settings):
        """Refuse settings an instance's Android version can't run. A version we don't offer
        (#0's, stock on Android 10 or not synced yet) is checked at start."""
        if android not in catalog.VERSIONS:
            return
        picked = next((g for g in gpu.gpus() if g.pci == settings.get("gpu")), None)
        if picked and picked.driver == "nvidia" and not catalog.get(android, "nvidia"):
            raise Error("Android {} has no NVIDIA build".format(android), "InvalidArgs")
        if settings.get("gpu") == "software" and catalog.get(android, "software", True) is False:
            raise Error("Android {} can't render in software".format(android), "InvalidArgs")

    def cpus_busy(self, iid):
        """The other instances' (cpus limit, pinned CPUs), for iid's pick: called under
        container._pin_lock right before iid's pick is written. A starting instance counts
        once its pick is written (until then its config holds its last run's pin), a stopping
        or deleting one no longer does."""
        up = active_ids()
        self.picked.add(iid)
        return [(i.get("cpus"), container.pinned_cpus(i)) for i in self.all_instances()
                if i.id != iid and (i.id in self.picked or i.id in up and i.id not in self.transient)]

    def disk_used(self, inst):
        """Bytes the instance's directory takes (data, writable layers); measured with du in a
        thread, at most once a minute, since List runs on the main loop."""
        val, at = self.disk.get(inst.id, ("", 0))
        if time.time() - at > 60:
            # in flight: a du slower than a minute mustn't pile up
            mark = self.disk[inst.id] = (val, float("inf"))

            def measure():
                size = val
                try:
                    args, fds = [inst.dir], []
                    if inst.index == 0:
                        # #0's data is stock's, in the user's home (bound at data/ only while running)
                        try:
                            fds.append(storage.open_stock_data(inst.owner_uid))
                            args = ["/proc/self/fd/{}".format(fds[0])] + [
                                os.path.join(inst.dir, n) for n in os.listdir(inst.dir) if n != "data"]
                        except OSError:
                            pass
                    # -x: not into the mounted rootfs (shared images); -D: through the fd link only;
                    # du exits 1 when Android deletes files mid-walk but still prints the total
                    try:
                        r = subprocess.run(["du", "-sxcD", "--block-size=1"] + args, capture_output=True,
                                           text=True, pass_fds=fds)
                    finally:
                        for fd in fds:
                            os.close(fd)
                    if r.stdout.split():
                        size = r.stdout.split()[-2]
                finally:
                    if self.disk.get(inst.id) is mark:      # not once deleted: a new one may take the number
                        self.disk[inst.id] = (size, time.time())
            threading.Thread(target=measure, daemon=True, name="du-" + inst.id).start()
        return val

    def set_transient(self, iid, st):
        if st:
            self.transient[iid] = st
        else:
            self.transient.pop(iid, None)
        GLib.idle_add(self._emit_state, iid)

    def _emit_state(self, iid):
        st = self.transient.get(iid) or lxc_state(iid) if os.path.isdir(paths.instance_dir(iid)) else "DELETED"
        if st == "DELETED":
            self.known.pop(iid, None)   # a new instance may take the number
        else:
            self.known[iid] = st
        self.StateChanged(iid, st)
        return False

    def info(self, inst):
        d = inst.info()
        d["state"] = self.state(inst.id)
        d["ip"] = self.net.ip_for(inst)
        d["session"] = "yes" if inst.id in self.sessions else "no"
        d["pending_id_reset"] = inst.cfg["instance"].get("pending_id_reset", "false")
        d["android"] = container.android_of(inst) or ""
        d["disk_used"] = self.disk_used(inst)
        d["adb_host"] = self.names.get(inst.id, "")
        d["mem_used"] = ""
        d["pinned"] = ""  # CPUs in use: the cpuset setting, or the ones picked at start
        if d["state"] in ACTIVE:
            for key, name in (("mem_used", "memory.current"), ("pinned", "cpuset.cpus")):
                try:
                    with open("/sys/fs/cgroup/lxc.payload.{}/{}".format(inst.container, name)) as f:
                        d[key] = f.read().strip()
                except OSError:
                    pass
        return d

    def run_async(self, iid, fn, reply, error, lock=True, owner=None):
        """owner: the caller's uid, checked again once the lock is ours. The work may wait for the
        lock behind a Delete, and a new instance of another user may take the freed number."""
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

    # -- hardware helper -----------------------------------------------------
    def start_helper(self, inst):
        self.stop_helper(inst.id)
        env = dict(os.environ)
        env["PYTHONPATH"] = os.path.dirname(paths.PKG_DIR) + os.pathsep + env.get("PYTHONPATH", "")
        p = subprocess.Popen([sys.executable, "-m", "waydroid_manager.daemon.hwhelper", inst.cfg_path],
                             stdout=subprocess.PIPE, stdin=subprocess.DEVNULL, text=True, errors="replace", env=env)
        self.helpers[inst.id] = p
        started = time.monotonic()

        def reader():
            for line in p.stdout:
                line = line.strip()
                if line.startswith("wdm:"):
                    GLib.idle_add(self.on_hw_event, inst.id, line[4:])
                elif line:
                    log.debug("%s hwhelper: %s", inst.id, line)
            p.stdout.close()
            p.wait()
            GLib.idle_add(self._helper_exited, inst.id, p, time.monotonic() - started)
        threading.Thread(target=reader, daemon=True, name="hw-" + inst.id).start()

    def _helper_exited(self, iid, p, ran):
        """A helper that died on its own (stop_helper forgets one first): without it Android's
        suspend and reboot requests go nowhere. One that dies right away isn't restarted."""
        if self.helpers.get(iid) is not p:
            return False
        self.helpers.pop(iid, None)     # a worker's stop_helper may have taken it since
        log.warning("%s: hardware helper exited (code %s)", iid, p.returncode)
        # not state(): a helper exits when its container stops, before the watcher sees that
        if ran > 10 and (self.transient.get(iid) or lxc_state(iid)) in ACTIVE:
            try:
                self.start_helper(Instance.load(iid))
            except FileNotFoundError:
                pass
        return False

    def stop_helper(self, iid):
        p = self.helpers.pop(iid, None)
        if p and p.poll() is None:
            p.terminate()
            try:
                p.wait(3)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()

    def on_hw_event(self, iid, word):
        if word in ("registered",):
            log.debug("%s: IHardware service registered", iid)
            return False
        log.info("%s: android requested %s", iid, word)
        if word == "suspend":
            if time.time() - self.last_close.get(iid, 0) < 15:
                return False  # already handled as a window close
            try:
                inst = Instance.load(iid)
            except FileNotFoundError:
                return False
            self.apply_action(iid, inst.get("idle_action"))
        elif word == "reboot":
            self.run_async(iid, lambda: self._restart(iid), lambda *a: None, lambda e: log.error("%s", e))
        elif word == "upgrade":
            log.warning("%s: in-Android OTA upgrade refused (images are shared); "
                        "use 'waydroid-manager images update'", iid)
        return False

    def apply_action(self, iid, action):
        if action == "stop":
            self.run_async(iid, lambda: self._stop(iid), lambda *a: None, lambda e: log.error("%s", e))
        elif action == "freeze":
            self.run_async(iid, lambda: self._freeze(iid), lambda *a: None, lambda e: log.error("%s", e))

    # -- core operations (run in worker threads, instance lock held) -----------
    def _start(self, iid, uid, session, sender):
        inst = Instance.load(iid)
        st = lxc_state(iid)
        if st == "UNKNOWN":
            raise Error("can't tell whether instance #{} is running; try again".format(iid), "Busy")
        if st in ACTIVE:
            # Re-attach (e.g. after a daemon restart) or a second session
            cur = self.sessions.get(iid)
            if cur and cur["sender"] != sender and self._name_alive(cur["sender"]):
                raise Error("instance #{} is already running in another session".format(iid), "Busy")
            GLib.idle_add(self._attach_session, iid, uid, session, sender)
            if iid not in self.helpers:
                self.start_helper(inst)
            return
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
        if inst.cfg["instance"].get("pending_id_reset") == "true":
            threading.Thread(target=self._finish_id_reset, args=(iid,), daemon=True).start()
        if inst.index and catalog.get(inst.get("android"), "provision") and \
                inst.cfg["instance"].get("set_up") != "true":
            threading.Thread(target=self._finish_setup, args=(iid,), daemon=True).start()

    def _finish_setup(self, iid):
        try:
            if not container.wait_boot(Instance.load(iid)):
                return
            with self.locks[iid]:
                inst = Instance.load(iid)
                container.finish_setup(inst)
                inst.cfg["instance"]["set_up"] = "true"
                inst.save()
            log.info("%s: marked as set up", iid)
        except Exception:  # noqa: BLE001
            log.exception("%s: marking the device set up failed", iid)

    def _finish_id_reset(self, iid):
        try:
            inst = Instance.load(iid)
            if not container.wait_boot(inst):
                return
            time.sleep(5)
            with self.locks[iid]:
                res = storage.reset_ids_online(iid)
                inst = Instance.load(iid)
                inst.cfg["instance"]["pending_id_reset"] = "false"
                inst.save()
            log.info("%s: identity reset: %s", iid, "; ".join(res))
            GLib.idle_add(lambda: (self.ConfigChanged(iid), False)[1])
        except Exception:  # noqa: BLE001
            log.exception("%s: identity reset failed", iid)

    def _name_alive(self, name):
        try:
            return bool(self.dbus_info.NameHasOwner(name))
        except dbus.DBusException:
            return False

    def _attach_session(self, iid, uid, session, sender):
        old = self.sessions.pop(iid, None)
        if old and old.get("watch"):
            old["watch"].cancel()

        def owner_changed(new_owner):
            if not new_owner and self.sessions.get(iid, {}).get("sender") == sender:
                log.info("%s: session went away, stopping instance", iid)
                self._drop_session(iid)     # also ends this watch: a match rule each otherwise
                self.run_async(iid, lambda: self._stop(iid), lambda *a: None, lambda e: log.error("%s", e))
        watch = self.bus.watch_name_owner(sender, owner_changed)
        self.sessions[iid] = {"sender": sender, "uid": uid, "session": session, "watch": watch}
        return False

    def _close_key_fd(self, iid):
        with self.key_lock:
            fd = self.key_fds.pop(iid, None)
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass

    def send_key(self, iid, code):
        """Inject an evdev key straight into Android's keyboard input FIFO.

        The hwcomposer drops key codes >= 239 (e.g. KEYCODE_APP_SWITCH, 580),
        so these bypass Wayland. The writer stays open while the instance
        runs, so Android never sees end-of-file on the FIFO.
        """
        import struct
        for attempt in (0, 1):
            # a worker's _close_key_fd mustn't free the fd number while we write to it
            with self.key_lock:
                fd = self.key_fds.get(iid)
                if fd is None:
                    pid = container_pid(iid)
                    if not pid:
                        raise Error("instance #{} is not running".format(iid), "NotRunning")
                    # Android's /dev is writable from inside: don't follow its links to the host, and
                    # a tty planted there mustn't become our controlling terminal
                    fd = open_in_container(pid, "dev/input/wl_keyboard_events",
                                           os.O_WRONLY | os.O_NONBLOCK | os.O_NOCTTY)
                    if not stat.S_ISFIFO(os.fstat(fd).st_mode):
                        os.close(fd)
                        raise Error("instance #{}: keyboard input is not a FIFO".format(iid))
                    self.key_fds[iid] = fd
                try:
                    now = time.time()
                    sec, usec = int(now), int((now % 1) * 1e6)
                    os.write(fd, struct.pack("=qqHHi", sec, usec, 1, code, 1))
                    os.write(fd, struct.pack("=qqHHi", sec, usec + 1, 1, code, 0))
                    return
                except OSError:
                    with contextlib.suppress(OSError):
                        os.close(self.key_fds.pop(iid))
                    if attempt:
                        raise

    def _stop(self, iid):
        inst = Instance.load(iid)
        self._close_key_fd(iid)
        self.set_transient(iid, "STOPPING")
        self.stopping_by_us.add(iid)
        if iid in self.names:
            adb_disconnect(self.names[iid] + ":5555")
        try:
            self.stop_helper(iid)
            container.stop(inst)
        finally:
            self.stopping_by_us.discard(iid)
            self.set_transient(iid, None)
            GLib.idle_add(self._drop_session, iid)
            self._maybe_network_down()

    def _drop_session(self, iid):
        s = self.sessions.pop(iid, None)
        if s and s.get("watch"):
            s["watch"].cancel()
        return False

    def _maybe_network_down(self, exclude=None):
        def unused():
            return not any(i != exclude and (self.transient.get(i) == "STARTING"
                                             or lxc_state(i) in ACTIVE + ("UNKNOWN",))
                           for i in list_ids())
        self.net.ensure_down(unused)

    def _restart(self, iid):
        s = self.sessions.get(iid)
        if not s:
            return self._stop(iid)
        inst = Instance.load(iid)
        self._close_key_fd(iid)               # the old container's FIFO
        self.set_transient(iid, "STARTING")   # the session quits on a STOPPED
        try:
            self.stop_helper(iid)
            container.stop(inst, keep_stock=True)  # #0: stock Waydroid stays paused across the reboot
            session = dict(s["session"])
            session["background_start"] = "false"
            try:
                container.start(inst, self.net, self.hosts(), session, s["uid"], self.images_in_use,
                                lambda: self.cpus_busy(iid))
            except Exception:
                container.cleanup(inst)  # #0 didn't come back: give stock Waydroid back
                raise
            self.start_helper(Instance.load(iid))
        finally:
            self.picked.discard(iid)
            self.set_transient(iid, None)

    def _freeze(self, iid):
        inst = Instance.load(iid)
        container.freeze(inst)
        GLib.idle_add(self._emit_state, iid)

    def _unfreeze(self, iid):
        inst = Instance.load(iid)
        container.unfreeze(inst)
        GLib.idle_add(self._emit_state, iid)

    def _create(self, uid, opts):
        """Create an instance with the lowest free number; returns its id."""
        clone_from = opts.pop("clone_from", "")
        if clone_from == "0":
            clone_from = "default"
        reset_ids = opts.pop("reset_ids", "true") != "false"
        if clone_from and clone_from != "default":
            try:
                validate_id(clone_from)     # before it becomes a lock key: those are never dropped
            except ValueError as e:
                raise Error(e, "InvalidArgs")
        # counted again here: the check in Create() races with parallel calls
        if uid != 0 and sum(1 for i in self.all_instances() if i.owner_uid == uid and i.index) >= MAX_PER_USER:
            raise Error("instance limit reached ({} per user)".format(MAX_PER_USER), "LimitReached")
        sid = self._source_id(clone_from, uid) if clone_from else None
        # the source's lock: it can't start (and change its data) while it's copied
        with self.locks[sid] if sid else contextlib.nullcontext():
            src_data, src_fd = self._clone_source(clone_from, uid, sid) if clone_from else (None, None)
            try:
                return self._create_from(uid, opts, clone_from, src_data, reset_ids)
            finally:
                if src_fd is not None:
                    os.close(src_fd)

    def _create_from(self, uid, opts, clone_from, src_data, reset_ids):
        settings = {}
        props = {}
        android = None
        copy_system = True      # the clone gets the source's /system and /vendor changes
        if clone_from:
            if clone_from != "default":
                # A clone starts with the source's settings; options override them
                src = Instance.load(clone_from)
                for k in SETTINGS:
                    if k != "name" and k in src.cfg["instance"]:
                        settings[k] = src.cfg["instance"][k]
                if uid != 0 and any(settings.get(k) == "true" for k in ADMIN_SETTINGS):
                    # root turned these on for the source, not for its copies: a copy made by
                    # its owner gets neither, nor the /system changes made under them
                    for k in ADMIN_SETTINGS:
                        settings[k] = "false"
                    copy_system = False
                props.update(src.cfg["properties"])
                android = src.get("android")
            else:
                android = container.stock_android()
                if not android:
                    raise Error("stock Waydroid's Android version can't be cloned: it isn't one of "
                                + ", ".join(catalog.VERSIONS), "InvalidArgs")
        for k, v in opts.items():
            if k.startswith("prop:"):
                if v:
                    props[k[5:]] = validate_prop(k[5:], v, trusted=uid == 0)
                else:
                    props.pop(k[5:], None)
            else:
                settings[k] = validate_setting(k, v, trusted=uid == 0)
        if len(props) > MAX_PROPS:
            raise Error("at most {} properties per instance".format(MAX_PROPS), "InvalidArgs")
        # a directory left by a delete that failed half-way still holds its number
        used = [int(n) for n in os.listdir(paths.INSTANCES_DIR) if n.isdigit()]
        index = allocate_index(used)
        iid = str(index)
        if os.path.exists(paths.instance_dir(iid)):
            raise Error("instance #{} already exists on disk".format(iid), "Exists")
        settings.setdefault("name", "Instance {}".format(iid))
        # the copy of the source's data must run the source's Android
        if android and settings.setdefault("android", android) != android:
            raise Error("a copy runs its source's Android ({})".format(android), "InvalidArgs")
        android = settings.setdefault("android", catalog.DEFAULT)
        self.check_android(android, settings)
        image_id = images.latest(android) or images.install(android)
        inst = Instance.new(iid, index, uid, image_id, stock_waydroid_cfg(), props)
        for k, v in settings.items():
            inst.cfg["instance"][k] = v
        # The instance becomes visible with save(): hold its lock (Start waits) and mark
        # it busy until its data is complete
        with self.locks[iid]:
            if src_data:
                self.set_transient(iid, "CLONING")
                # on disk too: a clone the daemon never finished (crash, power loss) is removed
                # at the next start (reconcile) instead of booting on half its data
                inst.cfg["instance"]["incomplete"] = "true"
            # from here the store's gc sees the instance (should one have removed its set since
            # the pick, its first start fetches the set again)
            with images.lock:
                inst.save()
            try:
                container.ensure_dirs(inst)
                # before the copy: what it brings must never be usable from the host unguarded
                container.guard_data(inst)
                if src_data:
                    storage.copy_data(src_data, inst.data_dir)
                    if clone_from != "default" and copy_system:  # the source's own /system and /vendor changes
                        src_rw = os.path.join(paths.instance_dir(clone_from), "overlay_rw")
                        if os.path.isdir(src_rw) and not os.path.islink(src_rw):
                            os.chmod(src_rw, 0o700)     # cp -a gives the copy this mode
                        storage.copy_data(src_rw, os.path.join(inst.dir, "overlay_rw"))
                    pw = pwd.getpwuid(uid)
                    os.chown(inst.data_dir, uid, pw.pw_gid, follow_symlinks=False)
                    if reset_ids:
                        storage.reset_ids_offline(inst.data_dir)
                        inst.cfg["instance"]["pending_id_reset"] = "true"
                    inst.cfg["instance"]["cloned_from"] = clone_from
                    inst.cfg["instance"].pop("incomplete", None)
                    inst.save()
            except Exception:
                storage.delete_instance_files(inst)
                raise
            finally:
                self.set_transient(iid, None)
        self.refresh_hosts()
        GLib.idle_add(lambda: (self.InstanceAdded(iid), False)[1])
        return iid

    def _source_id(self, src, uid):
        """Instance whose data a clone of src copies: 'default' is #0's if #0 is the caller's."""
        if src != "default":
            return src
        try:
            return "0" if Instance.load("0").owner_uid == uid else src
        except FileNotFoundError:
            return src

    def _clone_source(self, src, uid, sid):
        """Returns (path to copy from, fd to close afterwards or None)."""
        if src == "default":
            if stockctl.container_state() != "STOPPED":
                raise Error("stop the stock Waydroid session first ('waydroid session stop')", "Busy")
            if sid == "0" and lxc_state("0") != "STOPPED":  # #0 runs on the same data
                raise Error("stop instance #0 before cloning it", "Busy")
            try:
                fd = storage.open_stock_data(uid)
            except OSError:
                raise Error("no stock Waydroid data found at {}".format(storage.stock_data_path(uid)), "NotFound")
            return "/proc/{}/fd/{}".format(os.getpid(), fd), fd
        sinst = self.load(src)
        self.check_owner(sinst, uid)
        if self.transient.get(sinst.id) or lxc_state(sinst.id) != "STOPPED":
            raise Error("stop instance #{} before cloning it".format(src), "Busy")
        return sinst.data_dir, None

    def _delete(self, iid):
        inst = Instance.load(iid)
        if lxc_state(iid) != "STOPPED":
            self._stop(iid)
        self.set_transient(iid, "DELETING")
        self._close_key_fd(iid)
        self.last_close.pop(iid, None)
        self.config_turn.pop(iid, None)
        try:
            storage.delete_instance_files(inst)
        finally:
            self.transient.pop(iid, None)
            self.known.pop(iid, None)       # may say DELETING: a new instance can take the number
            self.disk.pop(iid, None)        # last: a List meanwhile measures it again
        self.refresh_hosts()
        GLib.idle_add(lambda: (self.InstanceRemoved(iid), False)[1])

    # -- D-Bus API -------------------------------------------------------------
    @dbus.service.method(paths.DBUS_IFACE, in_signature="", out_signature="a{ss}")
    def GetInfo(self):
        warn = stock.check_version() or ""
        return {"version": __version__, "stock_version": stock.version(), "warnings": warn,
                "subnet": str(self.net.cfg.network), "bridge": self.net.cfg.bridge,
                "image": images.current_id(), "stock_image": images.stock_image_id(),
                "firewall": describe_blockers(self.net.blockers), "firewall_consent": firewall_consent()}

    @dbus.service.method(paths.DBUS_IFACE, in_signature="s", out_signature="",
                         sender_keyword="sender", async_callbacks=("reply", "error"))
    def SetHostFirewall(self, answer, sender, reply, error):
        """Root only: allow (or deny) adding rules for the bridge to the host's own firewall, where it
        drops devices' traffic (netconfig.firewall_blockers)."""
        if self.caller(sender) != 0:
            return error(Error("only root can change the host's firewall", "AccessDenied"))
        if answer not in ("allow", "deny"):
            return error(Error("expected allow or deny", "InvalidArgs"))

        def apply():
            set_firewall_consent(str(answer))
            with self.net.lock:
                if self.net.is_up():
                    self.net.sync_firewall()
        self.run_async("__network__", apply, reply, error, lock=False)

    @dbus.service.method(paths.DBUS_IFACE, in_signature="", out_signature="aa{ss}", sender_keyword="sender")
    def List(self, sender):
        """The caller's instances (root: everyone's)."""
        uid = self.caller(sender)
        self.ensure_stock_instance(uid)
        return [self.info(i) for i in self.all_instances() if uid == 0 or i.owner_uid == uid]

    @dbus.service.method(paths.DBUS_IFACE, in_signature="s", out_signature="a{ss}", sender_keyword="sender")
    def Get(self, iid, sender):
        inst = self.load(iid)
        self.check_owner(inst, self.caller(sender))
        return self.info(inst)

    @dbus.service.method(paths.DBUS_IFACE, in_signature="a{ss}", out_signature="s",
                         sender_keyword="sender", async_callbacks=("reply", "error"))
    def Create(self, opts, sender, reply, error):
        """Create (or clone, with opts["clone_from"]) an instance; returns its number."""
        uid = self.caller(sender)
        if uid != 0 and sum(1 for i in self.all_instances() if i.owner_uid == uid and i.index) >= MAX_PER_USER:
            return error(Error("instance limit reached ({} per user)".format(MAX_PER_USER), "LimitReached"))
        # Creates are serialised: the lowest free number is reserved by creating its directory
        self.run_async("__create__", lambda: self._create(uid, _s(opts)), reply, error)

    @dbus.service.method(paths.DBUS_IFACE, in_signature="s", out_signature="",
                         sender_keyword="sender", async_callbacks=("reply", "error"))
    def Delete(self, iid, sender, reply, error):
        try:
            inst = self.load(iid)
            self.check_owner(inst, self.caller(sender))
            if inst.index == 0:
                raise Error("#0 is your stock Waydroid; it can't be deleted", "InvalidArgs")
        except Error as e:
            return error(e)
        self.run_async(inst.id, lambda: self._delete(inst.id), reply, error, owner=self.caller(sender))

    @dbus.service.method(paths.DBUS_IFACE, in_signature="sa{ss}", out_signature="",
                         sender_keyword="sender", async_callbacks=("reply", "error"))
    def SetConfig(self, iid, values, sender, reply, error):
        try:
            inst = self.load(iid)
            uid = self.caller(sender)
            self.check_owner(inst, uid)
        except Error as e:
            return error(e)
        values = _s(values)
        # In a worker: the lock may be held for minutes (a start, an APK install). One at a time, in
        # the order they came: workers all waiting on the lock would take it in any order, and an
        # older window size could be saved last.
        prev, mine = self.config_turn.get(inst.id), threading.Event()
        self.config_turn[inst.id] = mine

        def save():
            cur = Instance.load(inst.id)
            was_writable = cur.getbool("system_writable")
            try:
                for k, v in values.items():
                    if k.startswith("prop:"):
                        key = k[5:]
                        if v == "":
                            cur.cfg["properties"].pop(key, None)
                        else:
                            cur.cfg["properties"][key] = validate_prop(key, v, trusted=uid == 0)
                    elif k in CREATE_ONLY:
                        raise ValueError("{} is chosen when an instance is created".format(k))
                    else:
                        # an owner may keep (or send back, as the settings dialog does) what root
                        # turned on; only turning one on takes root
                        cur.set(k, v, trusted=uid == 0 or k in ADMIN_SETTINGS and cur.get(k) == "true")
                if was_writable and not cur.getbool("system_writable"):
                    cur.cfg["instance"]["wipe_overlay_rw"] = "true"
                if len(cur.cfg["properties"]) > MAX_PROPS:
                    raise ValueError("at most {} properties per instance".format(MAX_PROPS))
                self.check_android(container.android_of(cur), {k: cur.get(k) for k in SETTINGS})
            except ValueError as e:
                raise Error(e, "InvalidArgs")
            cur.save()
            if "name" in values:
                self.refresh_names()

        def work():
            if prev:
                prev.wait()             # before the lock: the previous call needs it
            try:
                with self.locks[inst.id]:
                    save()
            finally:
                mine.set()

        def done():
            self.ConfigChanged(inst.id)
            reply()
        self.run_async(inst.id, work, done, error, lock=False, owner=self.caller(sender))

    @dbus.service.method(paths.DBUS_IFACE, in_signature="sa{ss}", out_signature="",
                         sender_keyword="sender", async_callbacks=("reply", "error"))
    def Start(self, iid, session, sender, reply, error):
        try:
            inst = self.load(iid)
            uid = self.caller(sender)
            self.check_owner(inst, uid)
            session = _s(session)
            pid = int(self.dbus_info.GetConnectionUnixProcessID(sender))
            if uid != 0 and str(pid) != session.get("pid"):
                raise Error("invalid session pid", "AccessDenied")
            if uid == 0 and inst.owner_uid != 0:
                uid = inst.owner_uid  # root starting a user's instance: use the owner's sockets
            if self.transient.get(inst.id) in ("STARTING", "STOPPING", "CLONING", "DELETING"):
                raise Error("instance #{} is busy ({})".format(inst.id, self.transient[inst.id]), "Busy")
        except Error as e:
            return error(e)
        except (ValueError, dbus.DBusException) as e:
            return error(Error(e))
        self.run_async(inst.id, lambda: self._start(inst.id, uid, session, str(sender)), reply, error,
                       owner=self.caller(sender))

    @dbus.service.method(paths.DBUS_IFACE, in_signature="s", out_signature="",
                         sender_keyword="sender", async_callbacks=("reply", "error"))
    def Stop(self, iid, sender, reply, error):
        try:
            inst = self.load(iid)
            self.check_owner(inst, self.caller(sender))
        except Error as e:
            return error(e)
        self.run_async(inst.id, lambda: self._stop(inst.id), reply, error, owner=self.caller(sender))

    @dbus.service.method(paths.DBUS_IFACE, in_signature="s", out_signature="",
                         sender_keyword="sender", async_callbacks=("reply", "error"))
    def Restart(self, iid, sender, reply, error):
        """Reboot a running instance's Android in place: its session and window stay."""
        try:
            inst = self.load(iid)
            self.check_owner(inst, self.caller(sender))
            if inst.id not in self.sessions or lxc_state(inst.id) not in ACTIVE:
                raise Error("instance #{} is not running".format(inst.id), "NotRunning")
        except Error as e:
            return error(e)
        log.info("%s: restart requested", inst.id)
        self.run_async(inst.id, lambda: self._restart(inst.id), reply, error, owner=self.caller(sender))

    @dbus.service.method(paths.DBUS_IFACE, in_signature="ss", out_signature="",
                         sender_keyword="sender", async_callbacks=("reply", "error"))
    def AuthorizeAdbKey(self, iid, key, sender, reply, error):
        """Trust the caller's adb public key in their running instance, like the emulator does:
        adb connects without Android's "Allow USB debugging?" prompt."""
        try:
            inst = self.load(iid)
            self.check_owner(inst, self.caller(sender))
            key = validate_adb_key(key)
        except ValueError as e:
            return error(Error(e, "InvalidArgs"))
        except Error as e:
            return error(e)

        def work():
            pid = container_pid(inst.id)
            if not pid:
                raise Error("instance #{} is not running".format(inst.id), "NotRunning")
            # Android's /data is writable from inside: don't follow its links (or hard links) to other files
            fd = open_in_container(pid, "data/misc/adb/adb_keys",
                                   os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOCTTY | os.O_NONBLOCK, 0o640)
            with os.fdopen(fd, "r+") as f:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                    raise Error("instance #{}: adb_keys is not a plain file".format(inst.id))
                if st.st_size > ADB_KEYS_MAX:
                    raise Error("instance #{}: adb_keys is too large".format(inst.id))
                old = f.read(ADB_KEYS_MAX)
                if key not in old.splitlines():
                    f.write(("" if not old or old.endswith("\n") else "\n") + key + "\n")
                os.fchown(fd, AID_SYSTEM, AID_SHELL)
                os.fchmod(fd, 0o640)
        self.run_async(inst.id, work, reply, error, lock=False, owner=self.caller(sender))

    @dbus.service.method(paths.DBUS_IFACE, in_signature="s", out_signature="",
                         sender_keyword="sender", async_callbacks=("reply", "error"))
    def Freeze(self, iid, sender, reply, error):
        try:
            inst = self.load(iid)
            self.check_owner(inst, self.caller(sender))
        except Error as e:
            return error(e)
        self.run_async(inst.id, lambda: self._freeze(inst.id), reply, error, owner=self.caller(sender))

    @dbus.service.method(paths.DBUS_IFACE, in_signature="s", out_signature="",
                         sender_keyword="sender", async_callbacks=("reply", "error"))
    def Unfreeze(self, iid, sender, reply, error):
        try:
            inst = self.load(iid)
            self.check_owner(inst, self.caller(sender))
        except Error as e:
            return error(e)
        self.run_async(inst.id, lambda: self._unfreeze(inst.id), reply, error, owner=self.caller(sender))

    @dbus.service.method(paths.DBUS_IFACE, in_signature="s", out_signature="", sender_keyword="sender")
    def ReportClose(self, iid, sender):
        inst = self.load(iid)
        self.check_owner(inst, self.caller(sender))
        self.last_close[inst.id] = time.time()
        action = inst.get("close_action")
        log.info("%s: window closed, close_action=%s", inst.id, action)
        self.apply_action(inst.id, action)

    @dbus.service.method(paths.DBUS_IFACE, in_signature="shs", out_signature="s",
                         sender_keyword="sender", async_callbacks=("reply", "error"))
    def InstallApk(self, iid, fd, filename, sender, reply, error):
        try:
            inst = self.load(iid)
            self.check_owner(inst, self.caller(sender))
            raw = _regular_fd(fd, write=False)
        except Error as e:
            return error(e)

        def work():
            try:
                st = lxc_state(inst.id)
                if st == "FROZEN":
                    container.unfreeze(inst)
                elif st != "RUNNING":
                    raise Error("instance #{} is not running".format(inst.id), "NotRunning")
            except BaseException:
                os.close(raw)
                raise
            return storage.install_apk(inst, raw, str(filename))
        self.run_async(inst.id, work, reply, error, owner=self.caller(sender))

    @dbus.service.method(paths.DBUS_IFACE, in_signature="su", out_signature="", sender_keyword="sender")
    def SendKey(self, iid, code, sender):
        """Press and release an evdev key in the instance (e.g. 580 = Recents)."""
        inst = self.load(iid)
        self.check_owner(inst, self.caller(sender))
        if not 1 <= int(code) <= 767:
            raise Error("invalid key code {}".format(code), "InvalidArgs")
        try:
            self.send_key(inst.id, int(code))
        except OSError as e:
            raise Error("could not send key: {}".format(e))

    @dbus.service.method(paths.DBUS_IFACE, in_signature="sh", out_signature="", sender_keyword="sender")
    def WatchRotation(self, iid, fd, sender):
        """Write the instance's display rotation (0-3) to the passed pipe, a line every half second,
        until its reader goes away. Meanwhile the display turns for apps that want the other
        orientation."""
        inst = self.load(iid)
        self.check_owner(inst, self.caller(sender))
        raw = fd.take()
        try:
            if (not stat.S_ISFIFO(os.fstat(raw).st_mode)
                    or fcntl.fcntl(raw, fcntl.F_GETFL) & os.O_ACCMODE != os.O_WRONLY):
                raise Error("expected a pipe opened for writing", "InvalidArgs")
        except (OSError, Error):
            os.close(raw)
            raise
        threading.Thread(target=container.watch_rotation, args=(inst, raw), daemon=True,
                         name="rotation-" + inst.id).start()

    @dbus.service.method(paths.DBUS_IFACE, in_signature="sh", out_signature="t",
                         sender_keyword="sender", async_callbacks=("reply", "error"))
    def Screenshot(self, iid, fd, sender, reply, error):
        """Write a PNG of the instance's screen into the passed file descriptor."""
        try:
            inst = self.load(iid)
            self.check_owner(inst, self.caller(sender))
            raw = _regular_fd(fd, write=True)
        except Error as e:
            return error(e)
        st = lxc_state(inst.id)
        if st not in ACTIVE:
            os.close(raw)
            return error(Error("instance #{} is not running".format(inst.id), "NotRunning"))

        def work():
            if lxc_state(inst.id) == "FROZEN":       # idle-paused: wake it up for the capture
                with self.locks[inst.id]:
                    container.unfreeze(inst)
                GLib.idle_add(self._emit_state, inst.id)
            return dbus.UInt64(storage.screenshot(inst, raw))
        self.run_async(inst.id, work, reply, error, lock=False, owner=self.caller(sender))

    @dbus.service.method(paths.DBUS_IFACE, in_signature="sh", out_signature="",
                         sender_keyword="sender", async_callbacks=("reply", "error"))
    def SetWallpaper(self, iid, fd, sender, reply, error):
        """The instance's default wallpaper from an image the caller opened (so it can only be a
        file they can read); a non-image or empty file clears it. Takes effect at the next start."""
        try:
            inst = self.load(iid)
            self.check_owner(inst, self.caller(sender))
            raw = _regular_fd(fd, write=False)
        except Error as e:
            return error(e)

        def work():
            try:
                if os.fstat(raw).st_size == 0:
                    container.set_wallpaper(Instance.load(inst.id), None)
                else:
                    container.set_wallpaper(Instance.load(inst.id), raw)
            except ValueError as e:
                raise Error(e, "InvalidArgs")
            finally:
                os.close(raw)
        self.run_async(inst.id, work, reply, error, owner=self.caller(sender))

    @dbus.service.method(paths.DBUS_IFACE, in_signature="s", out_signature="s",
                         sender_keyword="sender", async_callbacks=("reply", "error"))
    def GetGsfId(self, iid, sender, reply, error):
        try:
            inst = self.load(iid)
            self.check_owner(inst, self.caller(sender))
        except Error as e:
            return error(e)
        self.run_async(inst.id, lambda: storage.gsf_id(inst), reply, error, lock=False, owner=self.caller(sender))

    @dbus.service.method(paths.DBUS_IFACE, in_signature="s", out_signature="a{ss}",
                         sender_keyword="sender", async_callbacks=("reply", "error"))
    def PrepareGpu(self, iid, sender, reply, error):
        """How the instance renders at its next start, called by its session before Start:
        {"mode": see gpu.mode, "renderer": for nvidia, the directory of the renderer the session
        runs, "cpu_buffers": when the desktop can't import Android's buffers as dmabufs, how the
        session's proxy shows them: "shared" (CPU-rendered ones, mapped where they are) or the
        render node to copy them through (another GPU's under a desktop on NVIDIA)}. NVIDIA's
        binaries are downloaded on first use."""
        try:
            inst = self.load(iid)
            self.check_owner(inst, self.caller(sender))
        except Error as e:
            return error(e)

        def prepare():
            mode, node = container.render_for(inst)
            if mode != "nvidia":
                cpu = "shared" if mode == "vkms" else node if mode == "gpu" and gpu.nvidia_display() else ""
                return {"mode": mode, "renderer": "", "cpu_buffers": cpu or ""}
            nvidia.guest_layers(catalog.get(container.android_of(inst), "nvidia"))
            # No GPU shows the desktop (gpu.mode): frames copied through NVIDIA's, to shared memory.
            # shortcut: the first NVIDIA card, the renderer's default; pick the renderer's card
            # when servers with mixed NVIDIA cards show up
            cpu = "" if gpu.nvidia_display() or gpu.host_gpu() else \
                next((g.node for g in gpu.gpus() if g.driver == "nvidia"), "")
            return {"mode": mode, "renderer": nvidia.host_dir(), "cpu_buffers": cpu}
        self.run_async(inst.id, prepare, reply, error, lock=False, owner=self.caller(sender))

    @dbus.service.method(paths.DBUS_IFACE, in_signature="", out_signature="s",
                         sender_keyword="sender", async_callbacks=("reply", "error"))
    def UpdateImages(self, sender, reply, error):
        """Fetch newer builds of the devices' Android versions (and sync stock's); returns
        the versions updated, comma-separated. Root, or a user with instances: downloads are GBs, and
        anyone on the system bus could otherwise start them."""
        uid = self.caller(sender)
        if uid != 0 and not any(i.owner_uid == uid for i in self.all_instances()):
            return error(Error("updating images needs root or an instance of your own", "AccessDenied"))
        self.run_async("__images__", lambda: ",".join(images.update(self.images_in_use)), reply, error)

    @dbus.service.method(paths.DBUS_IFACE, in_signature="", out_signature="aa{ss}")
    def Images(self):
        """The image sets in the store, with the instances using them."""
        users = collections.defaultdict(list)
        for i in self.all_instances():
            users[i.image_id].append(i.id)
        out = []
        for sid in images.available():
            d = dict(images.read_cfg(sid), id=sid, current="true" if sid == images.current_id() else "false",
                     used_by=",".join(users.get(sid, [])))
            d["size"] = str(sum(os.path.getsize(os.path.join(images.image_dir(sid), f))
                                for f in ("system.img", "vendor.img")))
            out.append(d)
        return out

    @dbus.service.signal(paths.DBUS_IFACE, signature="ss")
    def StateChanged(self, iid, state):
        pass

    @dbus.service.signal(paths.DBUS_IFACE, signature="s")
    def InstanceAdded(self, iid):
        pass

    @dbus.service.signal(paths.DBUS_IFACE, signature="s")
    def InstanceRemoved(self, iid):
        pass

    @dbus.service.signal(paths.DBUS_IFACE, signature="s")
    def ConfigChanged(self, iid):
        pass

    # -- background: state watcher, startup reconciliation ---------------------
    def watch_states(self):
        def loop():
            ticks = 0
            while True:
                time.sleep(3)
                ticks += 1
                self._watch_tick(ticks)
        threading.Thread(target=loop, daemon=True, name="state-watch").start()

    def _auto_sync(self, stock_id):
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

    def _watch_tick(self, ticks):
        if ticks % 10 == 1 and not self.syncing.is_set():   # every ~30 s
            try:
                stock_id = images.stock_image_id()
                # a failed sync (no space, a bad image) would copy GBs again every 30 s: retry when
                # stock's images change, or on `images update`
                if stock_id != self.sync_failed and images.stock_is_newer() and not images.stock_busy():
                    # in a thread of its own: copying GBs takes minutes, and the watcher must
                    # still see instances stop and reboot meanwhile
                    self.syncing.set()
                    threading.Thread(target=self._auto_sync, args=(stock_id,), daemon=True,
                                     name="image-sync").start()
            except Exception as e:  # noqa: BLE001 - the watcher must keep running
                log.warning("checking stock Waydroid's images: %s", e)
        try:
            up = active_ids()
            for iid in list_ids():
                if iid in self.transient or iid in self.stopping_by_us:
                    continue
                # only the daemon starts containers, and it records their state itself; one lxc-ls
                # for all still corrects a STOPPED recorded from a failed lxc-info
                if self.known.get(iid) == "STOPPED" and iid not in up:
                    continue
                st = lxc_state(iid)
                # act on where a container lands: a STOPPING caught on the way would hide a
                # RUNNING -> STOPPED (an Android reboot) from _on_observed
                if st not in ("RUNNING", "FROZEN", "STOPPED"):
                    continue
                if self.known.get(iid) != st:
                    GLib.idle_add(self._on_observed, iid, st)
        except Exception:  # noqa: BLE001 - a failed lxc-info (fork under memory pressure) must not end the watcher
            log.exception("state watcher")

    def _on_observed(self, iid, st):
        if iid not in list_ids():
            self.known.pop(iid, None)
            return False
        prev = self.known.get(iid)
        self.known[iid] = st
        if (st == "STOPPED" and prev in ACTIVE and iid not in self.transient and self._rebooted(iid)
                and self._reboot_allowed(iid)):
            log.info("%s: android rebooted, starting it again", iid)
            self.run_async(iid, lambda: self._restart(iid), lambda *a: None, lambda e: log.error("%s", e))
            return False   # no STOPPED: the session would quit and take the instance down with it
        if st == "STOPPED" and prev in ACTIVE and iid not in self.transient:
            log.info("%s: container stopped on its own, cleaning up", iid)
            # by the time the lock is ours, the owner may have started it again
            self.run_async(iid, lambda: lxc_state(iid) == "STOPPED" and self._stop(iid),
                           lambda *a: None, lambda e: log.error("%s", e))
        self.StateChanged(iid, st)
        return False

    REBOOT_LIMIT, REBOOT_WINDOW = 3, 300.0

    def _reboot_allowed(self, iid):
        """Android reboots on request (an update, a setting) and after some crashes. One that
        reboots REBOOT_LIMIT times in REBOOT_WINDOW s is in a loop: it stays stopped instead."""
        now = time.monotonic()
        times = [t for t in self.reboots.get(iid, []) if now - t < self.REBOOT_WINDOW] + [now]
        self.reboots[iid] = times
        if len(times) > self.REBOOT_LIMIT:
            log.warning("%s: android rebooted %d times in %d s; leaving it stopped",
                        iid, len(times), self.REBOOT_WINDOW)
            self.reboots.pop(iid, None)
            return False
        return True

    def _rebooted(self, iid):
        """Whether Android stopped to reboot, with a session waiting for it. Its init lacks
        CAP_SYS_BOOT, so it exits on a reboot as on a power off; the reason stays in its
        persistent properties (bootstat clears it on the next boot). Only a fresh one counts:
        an instance that dies early in boot then can't restart forever on a stale reason."""
        if iid not in self.sessions:
            return False
        # Android writes this file: no links followed, a FIFO can't block the main loop, and a huge
        # file isn't read whole
        try:
            fd = open_beneath(Instance.load(iid).data_dir, "property/persistent_properties",
                              os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
        except OSError:
            return False
        with os.fdopen(fd, "rb") as f:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or time.time() - st.st_mtime > 30:
                return False
            return REBOOT_REASON_RE.search(f.read(PERSISTENT_PROPS_MAX)) is not None

    def reconcile(self):
        try:
            a = stock.make_args(paths.STATE_DIR, paths.STATE_DIR + "/none.cfg")
            container.binder.ensure_binderfs(a)
        except Exception as e:  # noqa: BLE001
            log.warning("binder setup: %s", e)
        active = False
        for inst in self.all_instances():
            if inst.cfg["instance"].get("incomplete") == "true":
                log.warning("%s: removing it: its clone didn't finish", inst.id)
                try:
                    storage.delete_instance_files(inst)
                except OSError as e:
                    log.error("%s: %s", inst.id, e)
                continue
            st = lxc_state(inst.id)
            if st == "UNKNOWN":
                # neither adopted nor cleaned up: the watcher settles it once lxc-info answers
                log.warning("%s: can't read its container's state", inst.id)
                active = True       # keep the network: it may be running
                continue
            self.known[inst.id] = st
            if st in ACTIVE:
                active = True
                log.info("%s: adopting running container", inst.id)
                self.start_helper(inst)
                if inst.index == 0 and not paths.systemd_booted():
                    try:
                        container.hold_stock()      # the old daemon's hold went with it
                    except Exception as e:  # noqa: BLE001
                        log.warning("%s: stock Waydroid isn't held back: %s", inst.id, e)
            else:
                container.cleanup(inst)
            try:
                container.guard_data(inst)
            except OSError as e:
                log.warning("%s: data isn't guarded (nosuid,nodev): %s", inst.id, e)
        if active:
            try:
                self.net.ensure_up(self.hosts())
            except Exception as e:  # noqa: BLE001
                log.error("network: %s", e)
        else:
            self.net.ensure_down()
        self.refresh_names()


def main():
    logging.basicConfig(level=logging.DEBUG if os.environ.get("WAYDROID_MANAGER_DEBUG") else logging.INFO,
                        format="%(levelname)s %(message)s", stream=sys.stderr)
    if not paths.systemd_booted():      # OpenRC, runit and D-Bus keep no log of their own
        try:
            h = logging.handlers.RotatingFileHandler(paths.DAEMON_LOG, maxBytes=5 << 20, backupCount=1)
            h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
            logging.getLogger().addHandler(h)
        except OSError as e:
            log.warning("no log file: %s", e)
    if os.geteuid() != 0:
        print("waydroid-manager-daemon must run as root", file=sys.stderr)
        return 1
    os.umask(0o022)
    for d in (paths.STATE_DIR, paths.INSTANCES_DIR, paths.LXC_PATH, paths.IMAGES_DIR, paths.RUN_DIR):
        os.makedirs(d, mode=0o755, exist_ok=True)
    w = stock.check_version()
    if w:
        log.warning(w)
    dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
    dbus.mainloop.glib.threads_init()
    bus = dbus.SystemBus()
    mgr = Manager(bus)
    mgr.reconcile()
    try:
        name = dbus.service.BusName(paths.DBUS_NAME, bus, do_not_queue=True)  # noqa: F841
    except dbus.exceptions.NameExistsException:
        log.error("another waydroid-manager daemon is running")
        return 1
    mgr.watch_states()
    loop = GLib.MainLoop()
    import signal
    from ..glibcompat import signal_add
    signal_add(signal.SIGTERM, loop.quit)
    signal_add(signal.SIGINT, loop.quit)
    log.info("waydroid-manager daemon %s ready (stock Waydroid %s)", __version__, stock.version())
    loop.run()
    for iid in list(mgr.helpers):
        mgr.stop_helper(iid)
    # Containers and dnsmasq keep running; a restarted daemon adopts them.
    return 0


if __name__ == "__main__":
    sys.exit(main())
