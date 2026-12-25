# SPDX-License-Identifier: GPL-3.0-or-later
"""palemu's root daemon: one process managing every instance, and its D-Bus API.

The API is on the system bus (com.palemu.Manager). Each call checks who is calling and whether the
instance is theirs; long operations run in worker threads under a per-instance lock, and results
and signals are delivered from the GLib main loop. The daemon never makes binder calls itself
(hwhelper.py). The work behind the API is in the Manager's mixins: core, status, lifecycle,
creating, helpers, keys and watcher.
"""
import collections
import fcntl
import logging
import logging.handlers
import os
import pwd
import signal
import stat
import sys
import threading
import time
from typing import Callable

import dbus
import dbus.exceptions
import dbus.mainloop.glib
import dbus.service
from gi.repository import GLib

from .. import __version__, catalog, gpu, paths, sharedfolder, stock
from ..glibcompat import signal_add
from ..instance import ACTIVE, BUSY, Instance
from ..schema import (ADMIN_SETTINGS, CREATE_ONLY, MAX_PROPS, SETTINGS, preset_of, preset_values, validate_adb_key,
                      validate_prop)
from ..netconfig import describe_blockers
from . import (clipboard, container, cpus, graphics, images, location, nvidia, rootfs, rotation, sharing, storage,
               streams, wallpaper)
from .core import CoreMixin
from .creating import MAX_PER_USER, CreateMixin
from .errors import Error, not_running
from .helpers import HelperMixin
from .keys import KeysMixin
from .lifecycle import LifecycleMixin
from .network import Network, firewall_consent, set_firewall_consent
from .status import StatusMixin
from .util import CommandError, container_pid, log, lxc_state, open_in_container
from .watcher import WatcherMixin

AID_SYSTEM, AID_SHELL = 1000, 2000   # adb_keys is system:shell 0640, as Android writes it on "Always allow"
ADB_KEYS_MAX = 1 << 20               # a few hundred keys; Android's adbd reads it whole too
KEY_CODES = range(1, 768)            # evdev key codes (KEY_MAX is 0x2ff)
LOG_MAX = 5 << 20


def _regular_fd(fd, write: bool) -> int:
    """Take a passed file descriptor; it must be a regular file open for reading (or writing).
    Pipes and the like could block a worker thread forever."""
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


def _pipe_for_writing(fd) -> int:
    """Take a passed file descriptor; it must be a pipe open for writing."""
    raw = fd.take()
    try:
        if (not stat.S_ISFIFO(os.fstat(raw).st_mode)
                or fcntl.fcntl(raw, fcntl.F_GETFL) & os.O_ACCMODE != os.O_WRONLY):
            raise Error("expected a pipe opened for writing", "InvalidArgs")
    except (OSError, Error):
        os.close(raw)
        raise
    return raw


def _with_preset(values: dict, cur) -> dict:
    """A performance preset becomes its cpus and memory; limits set by hand make it custom."""
    values = dict(values)
    preset = values.get("performance")
    if preset and preset != "custom":
        values.update(preset_values(preset))
    elif ("cpus" in values or "memory" in values) and "performance" not in values:
        values["performance"] = preset_of(values.get("cpus", cur.get("cpus")), values.get("memory", cur.get("memory")))
    return values


def _s(d) -> dict:
    return {str(k): str(v) for k, v in d.items()}


def _method(in_signature: str, out_signature: str, **kw):
    return dbus.service.method(paths.DBUS_IFACE, in_signature=in_signature, out_signature=out_signature,
                               sender_keyword="sender", **kw)


def _async_method(in_signature: str, out_signature: str):
    return _method(in_signature, out_signature, async_callbacks=("reply", "error"))


class Manager(CoreMixin, StatusMixin, LifecycleMixin, CreateMixin, HelperMixin, KeysMixin, WatcherMixin,
              dbus.service.Object):
    """The daemon's one object on the bus."""

    def __init__(self, bus):
        super().__init__(bus, paths.DBUS_PATH)
        self.bus = bus
        self.net = Network()
        self.net.on_move = self.refresh_names
        self.locks = collections.defaultdict(threading.Lock)
        self.transient = {}      # id -> STARTING/STOPPING/CLONING/DELETING
        self.recordings = {}     # id -> the stop event of its screen recording (RecordScreen)
        self.location_shells = location.Shells()   # SetLocation's shells into Android
        self.shares = sharing.Shares()      # the shared folder in each running device
        self.cast_relay = None              # while a running device has Cast on (watcher.py, cast.py)
        self.clipboards = clipboard.Announcer()     # the PC's text made Android's own copy
        self.picked = set()      # ids starting whose CPUs are picked (see cpus_busy)
        self.known = {}          # id -> last observed state
        self.broken = {}         # id -> why its settings can't be read, as last logged
        self.reboots = {}        # id -> monotonic times of its recent Android reboots
        self.syncing = threading.Event()   # an automatic image sync is running (_auto_sync)
        self.sessions = {}       # id -> dict(sender, pid, uid, watch, session)
        self.helpers = {}        # id -> Popen
        self.last_close = {}
        self.disk = {}           # id -> (bytes used as a string, time measured)
        self.names = {}          # id -> "palemu-<name>", its /etc/hosts name for adb
        self.names_lock = threading.Lock()   # computing and writing them, from several threads
        self.stopping_by_us = set()
        self.key_fds = {}        # id -> fd of the instance's keyboard FIFO (kept open while running)
        self.key_lock = threading.Lock()     # key_fds: written on the main loop, closed by workers
        self.config_turn = {}    # id -> Event set when its latest SetConfig is done
        self.sync_failed = None  # stock image id whose automatic sync failed
        self.dbus_info = dbus.Interface(bus.get_object("org.freedesktop.DBus", "/org/freedesktop/DBus"),
                                        "org.freedesktop.DBus")

    def _owned(self, iid: str, sender: str) -> tuple:
        """The instance iid, if the caller may act on it: (the instance, the caller's uid)."""
        inst = self.load(iid)
        uid = self.caller(sender)
        self.check_owner(inst, uid)
        return inst, uid

    def _owned_async(self, iid: str, sender: str, reply: Callable, error: Callable, work: Callable,
                     lock: bool = True) -> None:
        """A call that needs only the instance to be the caller's: work(inst) in a worker."""
        try:
            inst, uid = self._owned(iid, sender)
        except Error as e:
            return error(e)
        self.run_async(inst.id, lambda: work(inst), reply, error, lock=lock, owner=uid)

    # -- the daemon ---------------------------------------------------------------------------

    @dbus.service.method(paths.DBUS_IFACE, in_signature="", out_signature="a{ss}")
    def GetInfo(self):
        warn = stock.check_version() or ""
        return {"version": __version__, "stock_version": stock.version(), "warnings": warn,
                "subnet": str(self.net.cfg.network), "bridge": self.net.cfg.bridge,
                "image": images.current_id(), "stock_image": images.stock_image_id(),
                "firewall": describe_blockers(self.net.blockers), "firewall_consent": firewall_consent()}

    @_async_method("s", "")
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

    # -- instances ----------------------------------------------------------------------------

    @_method("", "aa{ss}")
    def List(self, sender):
        """The caller's instances (root: everyone's)."""
        uid = self.caller(sender)
        self.ensure_stock_instance(uid)
        out = []
        for inst in self.all_instances():
            if uid == 0 or inst.owner_uid == uid:
                try:
                    out.append(self.info(inst))
                except Exception:  # noqa: BLE001 - one device's trouble must not hide the others
                    log.exception("%s: left out of the list", inst.id)
        return out

    @_method("s", "a{ss}")
    def Get(self, iid, sender):
        inst, _uid = self._owned(iid, sender)
        return self.info(inst)

    @_async_method("a{ss}", "s")
    def Create(self, opts, sender, reply, error):
        """Create (or clone, with opts["clone_from"]) an instance; returns its number."""
        uid = self.caller(sender)
        if self.at_user_limit(uid):
            return error(Error("instance limit reached ({} per user)".format(MAX_PER_USER), "LimitReached"))
        # Creates are serialised: the lowest free number is reserved by creating its directory
        self.run_async("__create__", lambda: self._create(uid, _s(opts)), reply, error)

    @_async_method("shh", "t")
    def ExportDevice(self, iid, fd, extras_fd, sender, reply, error):
        """Save a stopped instance into a file the caller opened for writing (palemu export),
        with the caller's controls and macros for it (a small tar, extras_fd). Returns its size."""
        try:
            inst, uid = self._owned(iid, sender)
            out = _regular_fd(fd, write=True)
        except Error as e:
            return error(e)
        try:
            extras = _regular_fd(extras_fd, write=False)
        except Error as e:
            os.close(out)
            return error(e)

        def work():
            try:
                return dbus.UInt64(self._export(inst.id, uid, out, extras))
            finally:
                os.close(out)
                os.close(extras)
        self.run_async(inst.id, work, reply, error, owner=uid)

    @_async_method("hha{ss}", "a{ss}")
    def ImportDevice(self, fd, extras_out_fd, opts, sender, reply, error):
        """A new instance from a device file (palemu import). opts: mode copy|restore, name.
        The file's controls and macros go back to the caller through extras_out_fd. Returns
        {"id", "warning"}."""
        uid = self.caller(sender)
        try:
            src = _regular_fd(fd, write=False)
        except Error as e:
            return error(e)
        try:
            extras = _regular_fd(extras_out_fd, write=True)
        except Error as e:
            os.close(src)
            return error(e)

        def work():
            try:
                return dbus.Dictionary(self._import(uid, src, extras, _s(opts)), signature="ss")
            finally:
                os.close(src)
                os.close(extras)
        # imports are creates: serialised with them, as the lowest free number is taken
        self.run_async("__create__", work, reply, error)

    @_async_method("sb", "")
    def SetBackground(self, iid, background, sender, reply, error):
        """Eco mode (cpus.set_background): the session says its window went to the background
        or came back. Only for a running device with eco on."""
        try:
            inst, uid = self._owned(iid, sender)
        except Error as e:
            return error(e)

        def work():
            if lxc_state(inst.id) not in ACTIVE:
                return
            fresh = Instance.load(inst.id)
            on = bool(background) and fresh.get("eco") == "on"
            try:
                cpus.set_background(inst.id, fresh.get("cpus"), on)
            except OSError as e:
                raise Error("can't change #{}'s CPU share: {}".format(inst.id, e), "Failed")
        self.run_async(inst.id, work, reply, error, lock=False, owner=uid)

    @_method("sh", "")
    def RecordScreen(self, iid, fd, sender):
        """Write the device's screen to the passed pipe as MP4 segments (streams.record_screen) until
        StopRecording or its reader closes it: the session's screen recording."""
        inst, _uid = self._owned(iid, sender)
        self.require_active(inst)
        if inst.id in self.recordings:
            raise Error("#{} is already being recorded".format(inst.id), "Busy")
        raw = _pipe_for_writing(fd)
        stop = threading.Event()
        self.recordings[inst.id] = stop

        def run():
            try:
                streams.record_screen(inst, raw, stop)
            finally:
                self.recordings.pop(inst.id, None)
        threading.Thread(target=run, daemon=True, name="record-" + inst.id).start()

    @_method("s", "")
    def StopRecording(self, iid, sender):
        """Finish the device's recording: its last segment is written, then the pipe closes."""
        inst, _uid = self._owned(iid, sender)
        stop = self.recordings.get(inst.id)
        if stop:
            stop.set()

    @_async_method("sddd", "")
    def SetLocation(self, iid, lat, lon, accuracy, sender, reply, error):
        """Put the device at lat, lon (degrees), accurate to accuracy metres: Android's test gps
        provider, which apps see as a mock location (location.py). The session's virtual location."""
        def work(inst):
            self.require_active(inst)
            try:
                self.location_shells.set(inst.id, inst.container, float(lat), float(lon), float(accuracy))
            except location.LocationError as e:
                raise Error(str(e), "InvalidArgs")
            except CommandError as e:
                raise Error(str(e), "Failed")
        self._owned_async(iid, sender, reply, error, work, lock=False)

    @_async_method("s", "")
    def ClearLocation(self, iid, sender, reply, error):
        """Stop the device's virtual location: the test provider goes."""
        def work(inst):
            running = lxc_state(inst.id) in ACTIVE
            self.location_shells.clear(inst.id, inst.container if running else None)
        self._owned_async(iid, sender, reply, error, work, lock=False)

    @_async_method("s", "b")
    def ScanShared(self, iid, sender, reply, error):
        """Have Android index the device's shared folder as it is now (sharing.py): files put in
        it on the PC then show in galleries and file pickers, and files changed there are read
        whole. False if the folder isn't shared, or a scan that will see this change is waiting."""
        self._owned_async(iid, sender, reply, error, lambda inst: bool(self.shares.scan(inst.id)), lock=False)

    @_async_method("s", "b")
    def AnnounceClipboard(self, iid, sender, reply, error):
        """The PC's clipboard text reached Android (the window's "clipboard" event): make it
        Android's own copy, so apps that go by Android's notice of a copy (web pages) can paste
        it (clipboard.py). False if there was nothing to announce."""
        self._owned_async(iid, sender, reply, error, lambda inst: bool(self.clipboards.announce(inst)), lock=False)

    @_async_method("s", "")
    def Delete(self, iid, sender, reply, error):
        try:
            inst, uid = self._owned(iid, sender)
            if inst.index == 0:
                raise Error("#0 is your stock Waydroid; it can't be deleted", "InvalidArgs")
        except Error as e:
            return error(e)
        self.run_async(inst.id, lambda: self._delete(inst.id), reply, error, owner=uid)

    @_async_method("sa{ss}", "")
    def SetConfig(self, iid, values, sender, reply, error):
        try:
            inst, uid = self._owned(iid, sender)
        except Error as e:
            return error(e)
        values = _s(values)
        # In a worker: the lock may be held for minutes (a start, an APK install). One at a time, in
        # the order they came: workers all waiting on the lock would take it in any order, and an
        # older window size could be saved last.
        prev, mine = self.config_turn.get(inst.id), threading.Event()
        self.config_turn[inst.id] = mine

        def work():
            if prev:
                prev.wait()             # before the lock: the previous call needs it
            try:
                with self.locks[inst.id]:
                    self._save_config(inst.id, values, uid)
            finally:
                mine.set()

        def done():
            self.ConfigChanged(inst.id)
            reply()
        self.run_async(inst.id, work, done, error, lock=False, owner=uid)

    def _save_config(self, iid: str, values: dict, uid: int) -> None:
        cur = Instance.load(iid)
        was_writable = cur.getbool("system_writable")
        values = _with_preset(values, cur)
        try:
            for k, v in values.items():
                if k.startswith("prop:"):
                    key = k[len("prop:"):]
                    if v == "":
                        cur.cfg["properties"].pop(key, None)
                    else:
                        cur.cfg["properties"][key] = validate_prop(key, v, trusted=uid == 0)
                elif k in CREATE_ONLY:
                    raise ValueError("{} is chosen when an instance is created".format(k))
                else:
                    # an owner may keep (or send back, as the settings dialog does) what root turned
                    # on; only turning one on takes root
                    cur.set(k, v, trusted=uid == 0 or k in ADMIN_SETTINGS and cur.get(k) == "true")
            if was_writable and not cur.getbool("system_writable"):
                cur.cfg["instance"]["wipe_overlay_rw"] = "true"
            if len(cur.cfg["properties"]) > MAX_PROPS:
                raise ValueError("at most {} properties per instance".format(MAX_PROPS))
            self.check_android(rootfs.android_of(cur), {k: cur.get(k) for k in SETTINGS})
            if "shared_folder" in values and sharing.Shares.wanted(cur):
                why = sharedfolder.refused(sharing.Shares.wanted(cur), pwd.getpwuid(cur.owner_uid).pw_dir)
                if why:
                    raise ValueError(why)
        except ValueError as e:
            raise Error(e, "InvalidArgs")
        cur.save()
        if "name" in values:
            self.refresh_names()

    # -- running ------------------------------------------------------------------------------

    @_async_method("sa{ss}", "")
    def Start(self, iid, session, sender, reply, error):
        try:
            inst, uid = self._owned(iid, sender)
            owner = uid
            session = _s(session)
            pid = int(self.dbus_info.GetConnectionUnixProcessID(sender))
            if uid != 0 and str(pid) != session.get("pid"):
                raise Error("invalid session pid", "AccessDenied")
            if uid == 0 and inst.owner_uid != 0:
                uid = inst.owner_uid  # root starting a user's instance: use the owner's sockets
            if self.transient.get(inst.id) in BUSY:
                raise Error("instance #{} is busy ({})".format(inst.id, self.transient[inst.id]), "Busy")
        except Error as e:
            return error(e)
        except (ValueError, dbus.DBusException) as e:
            return error(Error(e))
        self.run_async(inst.id, lambda: self._start(inst.id, uid, session, str(sender)), reply, error, owner=owner)

    @_async_method("s", "")
    def Stop(self, iid, sender, reply, error):
        self._owned_async(iid, sender, reply, error, lambda inst: self._stop(inst.id))

    @_async_method("s", "")
    def Restart(self, iid, sender, reply, error):
        """Reboot a running instance's Android in place: its session and window stay."""
        try:
            inst, uid = self._owned(iid, sender)
            if inst.id not in self.sessions or lxc_state(inst.id) not in ACTIVE:
                raise not_running(inst.id)
        except Error as e:
            return error(e)
        log.info("%s: restart requested", inst.id)
        self.run_async(inst.id, lambda: self._restart(inst.id), reply, error, owner=uid)

    @_async_method("s", "")
    def Freeze(self, iid, sender, reply, error):
        self._owned_async(iid, sender, reply, error, lambda inst: self._freeze(inst.id))

    @_async_method("s", "")
    def Unfreeze(self, iid, sender, reply, error):
        self._owned_async(iid, sender, reply, error, lambda inst: self._unfreeze(inst.id))

    @_method("s", "")
    def ReportClose(self, iid, sender):
        inst, _uid = self._owned(iid, sender)
        self.last_close[inst.id] = time.time()
        action = inst.get("close_action")
        log.info("%s: window closed, close_action=%s", inst.id, action)
        self.apply_action(inst.id, action)

    @_async_method("s", "a{ss}")
    def PrepareGpu(self, iid, sender, reply, error):
        """How the instance renders at its next start, called by its session before Start:
        {"mode": see gpu.mode, "renderer": for nvidia, the directory of the renderer the session
        runs, "cpu_buffers": when the desktop can't import Android's buffers as dmabufs, how the
        session's proxy shows them: "shared" (CPU-rendered ones, mapped where they are) or the
        render node to copy them through (another GPU's under a desktop on NVIDIA)}. NVIDIA's
        binaries are downloaded on first use."""
        self._owned_async(iid, sender, reply, error, _prepare_gpu, lock=False)

    # -- inside Android -----------------------------------------------------------------------

    @_async_method("ss", "")
    def AuthorizeAdbKey(self, iid, key, sender, reply, error):
        """Trust the caller's adb public key in their running instance, like the emulator does:
        adb connects without Android's "Allow USB debugging?" prompt."""
        try:
            inst, uid = self._owned(iid, sender)
            key = validate_adb_key(key)
        except ValueError as e:
            return error(Error(e, "InvalidArgs"))
        except Error as e:
            return error(e)
        self.run_async(inst.id, lambda: _trust_adb_key(inst, key), reply, error, lock=False, owner=uid)

    @_async_method("shs", "s")
    def InstallApk(self, iid, fd, filename, sender, reply, error):
        try:
            inst, uid = self._owned(iid, sender)
            raw = _regular_fd(fd, write=False)
        except Error as e:
            return error(e)

        def work():
            try:
                st = lxc_state(inst.id)
                if st == "FROZEN":
                    container.unfreeze(inst)
                elif st != "RUNNING":
                    raise not_running(inst.id)
            except BaseException:
                os.close(raw)
                raise
            return streams.install_apk(inst, raw, str(filename))
        self.run_async(inst.id, work, reply, error, owner=uid)

    @_method("su", "")
    def SendKey(self, iid, code, sender):
        """Press and release an evdev key in the instance (e.g. 580 = Recents)."""
        inst, _uid = self._owned(iid, sender)
        if int(code) not in KEY_CODES:
            raise Error("invalid key code {}".format(code), "InvalidArgs")
        try:
            self.send_key(inst.id, int(code))
        except OSError as e:
            raise Error("could not send key: {}".format(e))

    @_method("sh", "")
    def WatchRotation(self, iid, fd, sender):
        """Write the instance's display rotation (0-3) to the passed pipe as it changes, until its
        reader goes away. Meanwhile the display turns for apps that want the other orientation."""
        inst, _uid = self._owned(iid, sender)
        raw = _pipe_for_writing(fd)
        threading.Thread(target=rotation.watch_rotation, args=(inst, raw), daemon=True,
                         name="rotation-" + inst.id).start()

    @_async_method("sh", "t")
    def Screenshot(self, iid, fd, sender, reply, error):
        """Write a PNG of the instance's screen into the passed file descriptor."""
        try:
            inst, uid = self._owned(iid, sender)
            raw = _regular_fd(fd, write=True)
        except Error as e:
            return error(e)
        if lxc_state(inst.id) not in ACTIVE:
            os.close(raw)
            return error(not_running(inst.id))

        def work():
            if lxc_state(inst.id) == "FROZEN":       # idle-paused: wake it up for the capture
                with self.locks[inst.id]:
                    container.unfreeze(inst)
                GLib.idle_add(self._emit_state, inst.id)
            return dbus.UInt64(streams.screenshot(inst, raw))
        self.run_async(inst.id, work, reply, error, lock=False, owner=uid)

    @_async_method("sh", "")
    def SetWallpaper(self, iid, fd, sender, reply, error):
        """The instance's default wallpaper from an image the caller opened (so it can only be a
        file they can read); an empty file clears it. Takes effect at the next start."""
        try:
            inst, uid = self._owned(iid, sender)
            raw = _regular_fd(fd, write=False)
        except Error as e:
            return error(e)

        def work():
            try:
                wallpaper.set_wallpaper(Instance.load(inst.id), None if os.fstat(raw).st_size == 0 else raw)
            except ValueError as e:
                raise Error(e, "InvalidArgs")
            finally:
                os.close(raw)
        self.run_async(inst.id, work, reply, error, owner=uid)

    @_async_method("s", "s")
    def GetGsfId(self, iid, sender, reply, error):
        self._owned_async(iid, sender, reply, error, storage.gsf_id, lock=False)

    # -- images -------------------------------------------------------------------------------

    @_async_method("", "s")
    def UpdateImages(self, sender, reply, error):
        """Fetch newer builds of the devices' Android versions (and sync stock's); returns the
        versions updated, comma-separated. Root, or a user with instances: downloads are GBs, and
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

    # -- signals ------------------------------------------------------------------------------

    @dbus.service.signal(paths.DBUS_IFACE, signature="ss")
    def StateChanged(self, iid, state):
        pass

    @dbus.service.signal(paths.DBUS_IFACE, signature="sss")
    def InstanceFailed(self, iid, why, detail):
        """A running device stopped and nobody asked it to, sent before its STOPPED. why: "crash"
        (Android ended by itself), "loop" (it kept rebooting) or "again" (it rebooted, and
        starting it again failed: detail says how)."""

    @dbus.service.signal(paths.DBUS_IFACE, signature="s")
    def InstanceAdded(self, iid):
        pass

    @dbus.service.signal(paths.DBUS_IFACE, signature="s")
    def InstanceRemoved(self, iid):
        pass

    @dbus.service.signal(paths.DBUS_IFACE, signature="s")
    def ConfigChanged(self, iid):
        pass


def _trust_adb_key(inst: Instance, key: str) -> None:
    pid = container_pid(inst.id)
    if not pid:
        raise not_running(inst.id)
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


def _prepare_gpu(inst: Instance) -> dict:
    """PrepareGpu's answer (its docstring says what it holds)."""
    mode, node = graphics.render_for(inst)
    if mode != "nvidia":
        cpu = "shared" if mode == "vkms" else node if mode == "gpu" and gpu.nvidia_display() else ""
        return {"mode": mode, "renderer": "", "cpu_buffers": cpu or ""}
    nvidia.guest_layers(catalog.get(rootfs.android_of(inst), "nvidia"))
    # No GPU shows the desktop (gpu.mode): frames copied through NVIDIA's, to shared memory.
    # shortcut: the first NVIDIA card, the renderer's default; pick the renderer's card when
    # servers with mixed NVIDIA cards show up
    cpu = "" if gpu.nvidia_display() or gpu.host_gpu() else \
        next((g.node for g in gpu.gpus() if g.driver == "nvidia"), "")
    return {"mode": mode, "renderer": nvidia.host_dir(), "cpu_buffers": cpu}


# -- entry point ------------------------------------------------------------------------------

def _setup_logging() -> None:
    logging.basicConfig(level=logging.DEBUG if os.environ.get("PALEMU_DEBUG") else logging.INFO,
                        format="%(levelname)s %(message)s", stream=sys.stderr)
    if not paths.systemd_booted():      # OpenRC, runit and D-Bus keep no log of their own
        try:
            h = logging.handlers.RotatingFileHandler(paths.DAEMON_LOG, maxBytes=LOG_MAX, backupCount=1)
            h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
            logging.getLogger().addHandler(h)
        except OSError as e:
            log.warning("no log file: %s", e)


def main() -> int:
    _setup_logging()
    if os.geteuid() != 0:
        print("palemu-daemon must run as root", file=sys.stderr)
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
    # the name first: a second daemon (started by hand) must leave before it cleans up what the
    # running one is doing (clones being filled, devices starting). Calls wait for the main loop.
    try:
        name = dbus.service.BusName(paths.DBUS_NAME, bus, do_not_queue=True)  # noqa: F841
    except dbus.exceptions.NameExistsException:
        log.error("another palemu daemon is running")
        return 1
    mgr = Manager(bus)
    mgr.reconcile()
    mgr.watch_states()
    loop = GLib.MainLoop()
    signal_add(signal.SIGTERM, loop.quit)
    signal_add(signal.SIGINT, loop.quit)
    log.info("palemu daemon %s ready (stock Waydroid %s)", __version__, stock.version())
    loop.run()
    for iid in list(mgr.helpers):
        mgr.stop_helper(iid)
    # Containers and dnsmasq keep running; a restarted daemon adopts them.
    return 0


if __name__ == "__main__":
    sys.exit(main())
