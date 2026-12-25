# SPDX-License-Identifier: GPL-3.0-or-later
"""Creating, cloning and deleting instances, and #0, the user's stock Waydroid.

A new instance takes the lowest free number. A clone copies its source's data (and, unless root's
settings forbid it, its /system and /vendor changes) and gets new identities: its Android IDs are
reset before its first boot and again once it has booted.
"""
import contextlib
import os
import shutil
import secrets
import tarfile
from typing import Callable, Optional

from gi.repository import GLib

from .. import catalog, paths, stock, stockctl
from ..instance import Instance, validate_id
from ..schema import ADMIN_SETTINGS, MAX_PER_USER, MAX_PROPS, NEW_DEVICE, SETTINGS, validate_prop, validate_setting
from ..registry import allocate_index
from . import images, rootfs, storage, transfer
from .wallpaper import wallpaper_path
from .errors import Error
from .util import active_ids, log, lxc_state

PROP_PREFIX = "prop:"       # an option or setting that is an Android property
IMPORT_RESERVE = 2 << 30    # free space an import or a clone leaves on the disk, whatever its size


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
        # the copy of the source's data must run the source's Android
        if android and settings.setdefault("android", android) != android:
            raise Error("a copy runs its source's Android ({})".format(android), "InvalidArgs")
        if not clone_from and catalog.get(settings.get("android", catalog.DEFAULT), "retired"):
            raise Error("Android {} is no longer offered for new devices: pick one of {}".format(
                settings["android"], ", ".join(catalog.offered())), "InvalidArgs")
        if src_data:
            _check_room(src_data)
        fill = (lambda inst: _fill_clone(inst, uid, clone_from, src_data, copy_system, reset_ids)) if src_data else None
        return self._new_instance(uid, settings, props, "CLONING", fill)

    def _new_instance(self, uid: int, settings: dict, props: dict, busy: str,
                      fill: Optional[Callable[[Instance], None]]) -> str:
        """A new instance with the lowest free number, from settings; fill (a clone's copy, an
        import) puts its data in while it shows as busy. Returns its id."""
        # a directory left by a delete that failed half-way still holds its number
        index = allocate_index([int(n) for n in os.listdir(paths.INSTANCES_DIR) if n.isdigit()])
        iid = str(index)
        if os.path.exists(paths.instance_dir(iid)):
            raise Error("instance #{} already exists on disk".format(iid), "Exists")
        settings.setdefault("name", "Instance {}".format(iid))
        android = settings.setdefault("android", catalog.DEFAULT)
        self.check_android(android, settings)
        image_id = images.latest(android) or images.install(android)
        inst = Instance.new(iid, index, uid, image_id, stock_waydroid_cfg(), props)
        for k, v in settings.items():
            inst.cfg["instance"][k] = v
        # The instance becomes visible with save(): hold its lock (Start waits) and mark it busy
        # until its data is complete
        with self.locks[iid]:
            if fill:
                self.set_transient(iid, busy)
                # on disk too: an instance the daemon never finished filling (crash, power loss) is
                # removed at the next start (reconcile) instead of booting on half its data
                inst.cfg["instance"]["incomplete"] = "true"
            # from here the store's gc sees the instance (should one have removed its set since the
            # pick, its first start fetches the set again)
            with images.lock:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(storage.delete_mark(iid))     # an earlier device's: not this one's
                inst.save()
            try:
                rootfs.ensure_dirs(inst, own_data=not fill)
                # before the fill: what it brings must never be usable from the host unguarded
                rootfs.guard_data(inst)
                if fill:
                    fill(inst)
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
            return dict(NEW_DEVICE), props, android, copy_system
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

    # -- a device as a file (transfer.py) -----------------------------------------------------

    def _export(self, iid: str, uid: int, out_fd: int, extras_fd: int) -> int:
        """Write a stopped instance into out_fd as a device file; returns the file's size."""
        inst = self.load(iid)
        self.check_owner(inst, uid)
        if inst.index == 0:
            raise Error("#0 is stock Waydroid's own data: clone it first, then export the clone", "InvalidArgs")
        if self.transient.get(iid) or lxc_state(iid) != "STOPPED":
            raise Error("stop #{} before exporting it".format(iid), "Busy")
        self.set_transient(iid, "EXPORTING")
        try:
            identity = inst.cfg["instance"].get("identity")
            if not identity:
                identity = inst.cfg["instance"]["identity"] = secrets.token_hex(8)
                inst.save()
            manifest = transfer.manifest_for(dict(inst.cfg["instance"]), dict(inst.cfg["properties"]), inst.name,
                                             identity, transfer.tree_size(inst.data_dir))
            transfer.write_archive(out_fd, manifest, inst.data_dir, wallpaper_path(inst), extras_fd)
            return os.fstat(out_fd).st_size
        finally:
            self.set_transient(iid, None)

    def _import(self, uid: int, in_fd: int, extras_out_fd: int, opts: dict) -> dict:
        """A new instance from a device file. opts: mode "copy" (a new phone: new identity, signed
        out) or "restore" (the same phone), name. Returns its id and any warning."""
        mode = opts.get("mode", "copy")
        if mode not in ("copy", "restore"):
            raise Error("mode is copy or restore", "InvalidArgs")
        if self.at_user_limit(uid):
            raise Error("instance limit reached ({} per user)".format(MAX_PER_USER), "LimitReached")
        reader = transfer.Reader(in_fd)
        extras = tarfile.open(fileobj=os.fdopen(os.dup(extras_out_fd), "wb"), mode="w|")
        try:
            m = transfer.check_manifest(reader.manifest_raw, trusted=uid == 0)
            need = os.fstat(in_fd).st_size * 3
            free = shutil.disk_usage(paths.INSTANCES_DIR).free
            if free < need:
                raise Error("not enough free space: the device needs about {} GB".format(need >> 30), "Failed")
            # what it may unpack to: its own count of its data, and never the disk's last GBs
            room = free - IMPORT_RESERVE
            told = (m.get("sizes") or {}).get("data") if isinstance(m.get("sizes"), dict) else None
            if isinstance(told, int) and told >= 0:
                room = min(room, told + told // 4 + (256 << 20))
            settings = dict(m["settings"], android=m["android"])
            name = opts.get("name") or m["name"]
            if name:
                settings["name"] = validate_setting("name", name)
            identity = m["identity"] if mode == "restore" and m["identity"] else secrets.token_hex(8)
            same = [i.id for i in self.all_instances()
                    if mode == "restore" and i.cfg["instance"].get("identity") == identity]
            iid = self._new_instance(uid, settings, m["properties"], "IMPORTING",
                                     lambda inst: _fill_import(inst, uid, reader, extras, mode, identity, room))
        finally:
            reader.close()
            extras.close()
        warning = ("the same phone as #{}: don't run them at the same time".format(", #".join(same))
                   if same else "")
        return {"id": iid, "warning": warning}

    # -- deleting -----------------------------------------------------------------------------

    def _delete(self, iid: str) -> None:
        inst = Instance.load(iid)
        if lxc_state(iid) != "STOPPED":
            self._stop(iid)
            # never under a running Android. UNKNOWN: lxc-info can't read a damaged container either
            st = lxc_state(iid)
            if st != "STOPPED" and (st != "UNKNOWN" or iid in active_ids()):
                raise Error("instance #{} didn't stop, so nothing was deleted; try again".format(iid), "Busy")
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


def _check_room(src_data: str) -> None:
    """Refuse a clone the disk has no room for: other devices are writing to it meanwhile, and one
    that fills up can lose their data. On btrfs and XFS the copy shares the source's blocks."""
    if storage.shares_blocks(src_data, paths.INSTANCES_DIR):
        return
    need, free = storage.tree_size(src_data), shutil.disk_usage(paths.INSTANCES_DIR).free
    if free - IMPORT_RESERVE < need:
        raise Error("not enough free space: the copy needs about {:.1f} GB, and {:.0f} GB kept free; {:.1f} GB "
                    "are free".format(need / (1 << 30), IMPORT_RESERVE / (1 << 30), free / (1 << 30)), "Failed")


def _fill_clone(inst: Instance, uid: int, clone_from: str, src_data: str, copy_system: bool,
                reset_ids: bool) -> None:
    """Copy the source's data (and its /system and /vendor changes) into the new instance."""
    storage.copy_data(src_data, inst.data_dir)
    if clone_from != "default" and copy_system:
        src_rw = os.path.join(paths.instance_dir(clone_from), "overlay_rw")
        if os.path.isdir(src_rw) and not os.path.islink(src_rw):
            os.chmod(src_rw, 0o700)     # cp -a gives the copy this mode
        storage.copy_data(src_rw, os.path.join(inst.dir, "overlay_rw"))
    rootfs.give_data(inst)
    if reset_ids:
        storage.reset_ids_offline(inst.data_dir)
        inst.cfg["instance"]["pending_id_reset"] = "true"
    inst.cfg["instance"]["cloned_from"] = clone_from
    inst.cfg["instance"].pop("incomplete", None)
    inst.save()


def _fill_import(inst: Instance, uid: int, reader, extras, mode: str, identity: str, room: int) -> None:
    """A device file's data into the new instance, every entry checked (transfer.Extractor)."""
    ex = transfer.Extractor(inst.data_dir, wallpaper_path(inst), extras, max_bytes=room)
    for m in reader.members():
        ex.member(reader.tf, m)
    ex.finish()
    rootfs.give_data(inst)
    if mode == "copy":
        storage.reset_ids_offline(inst.data_dir)
        inst.cfg["instance"]["pending_id_reset"] = "true"
    inst.cfg["instance"]["identity"] = identity
    inst.cfg["instance"].pop("incomplete", None)
    inst.save()
