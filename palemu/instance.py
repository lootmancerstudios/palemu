# SPDX-License-Identifier: GPL-3.0-or-later
"""A device as stored on disk: its identity, its paths, and instance.cfg.

instance.cfg uses the same format as stock waydroid.cfg so the stock helpers
can read it through ``args.config``:

  [waydroid]    stock-compatible keys (binder nodes, protocols, images, ...)
  [properties]  per-instance Android property overrides
  [instance]    palemu settings (kept out of [waydroid] because the
                stock config loader deletes unknown path-like keys there)
"""
import configparser
import io
import os
import re
import time
from typing import Optional

from . import files, paths
from .schema import SETTINGS, setting_default, validate_setting

# A device's state as the daemon reports it. Active: Android's container runs (or is paused).
# Busy: one of the daemon's own steps is under way on it.
ACTIVE = ("RUNNING", "FROZEN")
BUSY = ("STARTING", "STOPPING", "CLONING", "DELETING", "EXPORTING", "IMPORTING")

ID_RE = re.compile(r"^(0|[1-9][0-9]{0,2})$")        # instance ids are their numbers (#0: stock Waydroid)
MAX_INDEX = 240


def validate_id(iid) -> str:
    iid = "" if iid is None else str(iid)
    if ID_RE.match(iid) and int(iid) <= MAX_INDEX:
        return iid
    raise ValueError("invalid instance id '{}': instances are numbered 0-{}".format(iid, MAX_INDEX))


def mac_for_index(index: int) -> str:
    """Locally administered, unicast. The middle bytes are fixed, kept from the first versions so
    devices keep their address; :00:00 is the bridge's."""
    if index == 0:
        return "02:57:44:4d:ff:00"
    return "02:57:44:4d:{:02x}:{:02x}".format(index // 256, index % 256)


def veth_for_index(index: int) -> str:
    return "plm{}v".format(index)


def sound_name(iid: str) -> str:
    """The name a device's sound goes by on the user's sound server (daemon/fixes.py gives it,
    session/sound.py goes by it)."""
    return "Palemu " + iid


def binder_nodes(index: int) -> dict:
    return {k: "plm{}-{}".format(index, k) for k in ("binder", "vndbinder", "hwbinder")}


class Instance:
    """An instance as stored in /var/lib/palemu/instances/<id>/instance.cfg."""

    def __init__(self, iid, cfg: Optional[configparser.ConfigParser] = None):
        self.id = validate_id(iid)
        self.cfg = cfg or configparser.ConfigParser(interpolation=None)
        for sec in ("waydroid", "properties", "instance"):
            if sec not in self.cfg:
                self.cfg[sec] = {}

    # -- paths --------------------------------------------------------------
    @property
    def dir(self) -> str:
        return paths.instance_dir(self.id)

    @property
    def cfg_path(self) -> str:
        return os.path.join(self.dir, "instance.cfg")

    @property
    def data_dir(self) -> str:
        return os.path.join(self.dir, "data")

    @property
    def rootfs(self) -> str:
        return os.path.join(self.dir, "rootfs")

    @property
    def container(self) -> str:
        return paths.container_name(self.id)

    @property
    def lxc_dir(self) -> str:
        return paths.lxc_dir(self.id)

    # -- identity -----------------------------------------------------------
    @property
    def index(self) -> int:
        return int(self.cfg["instance"]["index"])

    @property
    def owner_uid(self) -> int:
        return int(self.cfg["instance"]["owner_uid"])

    @property
    def name(self) -> str:
        return self.cfg["instance"].get("name") or "Instance {}".format(self.id)

    @property
    def mac(self) -> str:
        return self.cfg["instance"].get("mac") or mac_for_index(self.index)

    @property
    def veth(self) -> str:
        return veth_for_index(self.index)

    @property
    def image_id(self) -> str:
        return self.cfg["instance"].get("image_id", "")

    def get(self, key: str) -> str:
        """A setting (its default if unset), or another [instance] key ("" if unset)."""
        if key == "name":
            return self.name
        if key in SETTINGS:
            return self.cfg["instance"].get(key) or setting_default(key)
        return self.cfg["instance"].get(key, "")

    def getbool(self, key: str) -> bool:
        return self.get(key) == "true"

    def set(self, key: str, value, trusted: bool = True) -> None:
        self.cfg["instance"][key] = validate_setting(key, value, trusted)

    def settings(self) -> dict:
        return {k: self.get(k) for k in SETTINGS}

    def binder(self, kind: str = "binder") -> str:
        """Binder node relative to /dev, as stored in [waydroid]."""
        return self.cfg["waydroid"][kind]

    # -- persistence --------------------------------------------------------
    @classmethod
    def new(cls, iid, index: int, owner_uid: int, image_id: str, waydroid_section: dict,
            properties: dict) -> "Instance":
        """A new device's config, not saved yet: its own binder nodes, MAC and image set."""
        inst = cls(iid)
        w = inst.cfg["waydroid"]
        for k, v in waydroid_section.items():
            w[k] = v
        for kind, node in binder_nodes(index).items():
            w[kind] = "binderfs/" + node
        w["images_path"] = os.path.join(paths.IMAGES_DIR, image_id) if image_id else w.get("images_path", "")
        for k, v in properties.items():
            inst.cfg["properties"][k] = v
        i = inst.cfg["instance"]
        i["index"] = str(index)
        i["owner_uid"] = str(owner_uid)
        i["created"] = str(int(time.time()))
        i["image_id"] = image_id
        i["mac"] = mac_for_index(index)
        return inst

    @classmethod
    def load(cls, iid, path: Optional[str] = None) -> "Instance":
        """FileNotFoundError if there is none; ValueError if its file is damaged (empty after a
        power cut, say): every device has its number in it."""
        cfg = configparser.ConfigParser(interpolation=None)
        p = path or os.path.join(paths.instance_dir(validate_id(iid)), "instance.cfg")
        try:
            if not cfg.read(p):
                raise FileNotFoundError("instance #{} does not exist".format(iid))
            inst = cls(iid, cfg)
            if not 0 <= inst.index <= MAX_INDEX:
                raise ValueError("index")
        except (configparser.Error, KeyError, ValueError) as e:
            raise ValueError("the settings of instance #{} are damaged ({})".format(iid, p)) from e
        return inst

    def save(self, path: Optional[str] = None) -> None:
        text = io.StringIO()
        self.cfg.write(text)
        # 0644: the CLI reads binder names/protocols from it
        files.write_atomic(path or self.cfg_path, text.getvalue(), 0o644, makedirs=True, durable=True)

    def info(self) -> dict:
        """Flat string dict for D-Bus / CLI display."""
        d = {"id": self.id, "index": str(self.index), "owner_uid": str(self.owner_uid),
             "mac": self.mac, "image_id": self.image_id,
             "binder": self.binder("binder"),
             "binder_protocol": self.cfg["waydroid"].get("binder_protocol", ""),
             "service_manager_protocol": self.cfg["waydroid"].get("service_manager_protocol", "")}
        d.update(self.settings())
        for k, v in self.cfg["properties"].items():
            d["prop:" + k] = v
        return d


def _dirs() -> list:
    try:
        return os.listdir(paths.INSTANCES_DIR)
    except FileNotFoundError:
        return []


def list_ids() -> list:
    """The ids of the devices on disk, in order."""
    ids = [n for n in _dirs()
           if ID_RE.match(n) and os.path.isfile(os.path.join(paths.INSTANCES_DIR, n, "instance.cfg"))]
    return sorted(ids, key=int)
