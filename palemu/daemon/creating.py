# SPDX-License-Identifier: GPL-3.0-or-later
"""Creating, cloning and deleting instances, and #0, the user's stock Waydroid.

A new instance takes the lowest free number. A clone copies its source's data (and, unless root's
settings forbid it, its /system and /vendor changes) and gets new identities: its Android IDs are
reset before its first boot and again once it has booted.
"""
import contextlib
import os
import pwd
import shutil
from typing import Optional

from gi.repository import GLib

from .. import catalog, paths, stock, stockctl
from ..instance import Instance, validate_id
from ..schema import ADMIN_SETTINGS, MAX_PROPS, SETTINGS, validate_prop, validate_setting
from ..registry import allocate_index
from . import images, rootfs, storage
from .errors import Error
from .util import log, lxc_state

MAX_PER_USER = 64           # instances a user may own, #0 not counted
PROP_PREFIX = "prop:"       # an option or setting that is an Android property


def stock_waydroid_cfg() -> dict:
    """Stock's [waydroid] section without what each instance has its own of."""
    w = dict(stock.load_stock_cfg()["waydroid"])
    for k in ("binder", "vndbinder", "hwbinder", "images_path"):
        w.pop(k, None)
    return w


class CreateMixin:
    """Creates, clones and deletes instances."""

    def at_user_limit(self, uid: int) -> bool:
        return uid != 0 and sum(1 for i in self.all_instances() if i.owner_uid == uid and i.index) >= MAX_PER_USER

    def ensure_stock_instance(self, uid: int) -> None:
        """#0: the caller's stock Waydroid data, run as a managed instance. Its data is bind-mounted
        in place at start, never copied (stockguard.mount_stock_data)."""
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
            rootfs.ensure_dirs(inst)
        except Exception:  # noqa: BLE001 - List works without #0; the next List tries again
            log.exception("creating #0 failed")
            shutil.rmtree(paths.instance_dir("0"), ignore_errors=True)
            return
        self.refresh_hosts()

    # -- creating -----------------------------------------------------------------------------

    def _create(self, uid: int, opts: dict) -> str:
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
        if self.at_user_limit(uid):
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

    def _create_from(self, uid: int, opts: dict, clone_from: str, src_data: Optional[str], reset_ids: bool) -> str:
        settings, props, android, copy_system = self._from_source(clone_from, uid)
        _apply_options(opts, settings, props, uid)
        # a directory left by a delete that failed half-way still holds its number
        index = allocate_index([int(n) for n in os.listdir(paths.INSTANCES_DIR) if n.isdigit()])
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
        # The instance becomes visible with save(): hold its lock (Start waits) and mark it busy
        # until its data is complete
        with self.locks[iid]:
            if src_data:
                self.set_transient(iid, "CLONING")
                # on disk too: a clone the daemon never finished (crash, power loss) is removed at
                # the next start (reconcile) instead of booting on half its data
                inst.cfg["instance"]["incomplete"] = "true"
            # from here the store's gc sees the instance (should one have removed its set since the
            # pick, its first start fetches the set again)
            with images.lock:
                inst.save()
            try:
                rootfs.ensure_dirs(inst)
                # before the copy: what it brings must never be usable from the host unguarded
                rootfs.guard_data(inst)
                if src_data:
                    _fill_clone(inst, uid, clone_from, src_data, copy_system, reset_ids)
            except Exception:
                storage.delete_instance_files(inst)
                raise
            finally:
                self.set_transient(iid, None)
        self.refresh_hosts()
        GLib.idle_add(lambda: (self.InstanceAdded(iid), False)[1])
        return iid

    def _from_source(self, clone_from: str, uid: int) -> tuple:
        """What a new instance starts from: (settings, props, its Android or None, whether it gets
        the source's /system changes). A clone starts with its source's; options override them."""
        settings, props, android, copy_system = {}, {}, None, True
        if not clone_from:
            return settings, props, android, copy_system
        if clone_from == "default":
            android = rootfs.stock_android()
            if not android:
                raise Error("stock Waydroid's Android version can't be cloned: it isn't one of "
                            + ", ".join(catalog.VERSIONS), "InvalidArgs")
            return settings, props, android, copy_system
        src = Instance.load(clone_from)
        for k in SETTINGS:
            if k != "name" and k in src.cfg["instance"]:
                settings[k] = src.cfg["instance"][k]
        if uid != 0 and any(settings.get(k) == "true" for k in ADMIN_SETTINGS):
            # root turned these on for the source, not for its copies: a copy made by its owner
            # gets neither, nor the /system changes made under them
            for k in ADMIN_SETTINGS:
                settings[k] = "false"
            copy_system = False
        props.update(src.cfg["properties"])
        return settings, props, src.get("android"), copy_system

    def _source_id(self, src: str, uid: int) -> str:
        """Instance whose data a clone of src copies: 'default' is #0's if #0 is the caller's."""
        if src != "default":
            return src
        try:
            return "0" if Instance.load("0").owner_uid == uid else src
        except FileNotFoundError:
            return src

    def _clone_source(self, src: str, uid: int, sid: str) -> tuple:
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

    # -- deleting -----------------------------------------------------------------------------

    def _delete(self, iid: str) -> None:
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


def _apply_options(opts: dict, settings: dict, props: dict, uid: int) -> None:
    """The caller's options over the source's: settings, and "prop:<key>" properties (empty
    removes one). Root-only values only from root."""
    for k, v in opts.items():
        if k.startswith(PROP_PREFIX):
            key = k[len(PROP_PREFIX):]
            if v:
                props[key] = validate_prop(key, v, trusted=uid == 0)
            else:
                props.pop(key, None)
        else:
            settings[k] = validate_setting(k, v, trusted=uid == 0)
    if len(props) > MAX_PROPS:
        raise Error("at most {} properties per instance".format(MAX_PROPS), "InvalidArgs")


def _fill_clone(inst: Instance, uid: int, clone_from: str, src_data: str, copy_system: bool,
                reset_ids: bool) -> None:
    """Copy the source's data (and its /system and /vendor changes) into the new instance."""
    storage.copy_data(src_data, inst.data_dir)
    if clone_from != "default" and copy_system:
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
