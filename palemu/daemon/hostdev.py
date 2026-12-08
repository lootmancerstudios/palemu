# SPDX-License-Identifier: GPL-3.0-or-later
"""What the container may reach of the host.

Android's root keeps CAP_MKNOD and CAP_SYS_ADMIN, as in stock Waydroid, so the device cgroup is
what keeps it from the host's disks and input: everything is denied but the standard character
devices and the nodes the device is given, each a node of its own rather than the host's. Also
here: the AppArmor profile, the loop devices apexd needs, and the kernel settings Android expects.
"""
import os
import re
import shutil
import stat
from typing import Optional

from .. import paths, stock
from ..files import write_atomic
from ..instance import Instance
from . import binder
from .util import CommandError, apparmor_profile_loaded, log, read_text, run


DEVICE_NODES = [
    "/dev/ashmem", "/dev/sw_sync", "/sys/kernel/debug/sync/sw_sync",
    "/dev/Vcodec", "/dev/MTK_SMI", "/dev/mdp_sync", "/dev/mtk_cmdq",
    "/dev/graphics", "/dev/pvr_sync", "/dev/ion",
]
# No device-mapper: Android 14 and 15's apexd maps its APEXes there when it can, and those
# mappings belong to the host: they outlive the container and collide between devices. Without
# it apexd mounts its loop devices directly, as 16 and 17 do.
# Android's root keeps CAP_MKNOD and CAP_SYS_ADMIN (stock's lxc.cap.keep): the device cgroup is what
# stops it from making a node for the host's disk, uinput or uhid (typing into the desktop) and
# opening it. Everything is denied but the standard character devices and the exact nodes the
# instance is given (device_rules). Device-mapper is never among them.
BASE_DEVICES = ("c 1:3", "c 1:5", "c 1:7", "c 1:8", "c 1:9", "c 1:11",   # null zero full random urandom kmsg
                "c 5:0", "c 5:1", "c 5:2", "c 136:*",                    # tty console ptmx pts
                "c 10:229", "c 10:200")                                   # fuse, tun (Android's VPNs)
# Host nodes stock passes in that Android has no business with: cameras and framebuffers (the
# host's webcam and screen), uhid (new input devices on the host)
DROPPED_NODES = ("/dev/video", "/dev/fb", "/dev/graphics/fb", "/dev/uhid")
# Standard nodes Android opens as they are on the host (already open to all there)
SHARED_NODES = ("/dev/zero", "/dev/null", "/dev/full", "/dev/tty", "/dev/fuse", "/dev/net/tun")
APPARMOR_PROFILE = "lxc-palemu"   # lxc-start may only switch to lxc-* profiles
# Stock Waydroid's profiles for Android's apps and adbd, stacked on the container's. Their rules
# name the container's profile and each other as signal and ptrace peers, so they are loaded under
# names of ours too, with every name rewritten: a copy that kept the stock names would log every
# signal between Palemu's own processes as a violation (Waydroid's profiles are in complain mode)
APPARMOR_HELPERS = {"android_app": "palemu_android_app", "adbd": "palemu_adbd"}
APPARMOR_FILE = os.path.join(paths.RUN_DIR, "apparmor-profile")


def mount_entry(line: str) -> Optional[list]:
    """'lxc.mount.entry = SRC DEST ...' -> [SRC, DEST, ...]; None for other lines."""
    key, sep, val = line.partition("=")
    return val.split() if sep and key.strip() == "lxc.mount.entry" else None


def harden_nodes(nodes: list) -> list:
    """Stock's node entries without DROPPED_NODES, and with only debugfs's sync directory (the
    HWC's sw_sync) instead of all of the host's debugfs, which Android's root could write."""
    out = []
    for line in nodes:
        e = mount_entry(line)
        src = e[0] if e else ""
        if any(src.startswith(d) for d in DROPPED_NODES):
            continue
        if src == "/sys/kernel/debug":
            out.append("lxc.mount.entry = tmpfs sys/kernel/debug tmpfs nosuid,nodev,noexec,size=4k,mode=755,optional 0 0")
            out.append("lxc.mount.entry = /sys/kernel/debug/sync sys/kernel/debug/sync none bind,create=dir,optional 0 0")
            continue
        out.append(line)
    return out


def _char_dev(path: str) -> Optional[os.stat_result]:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return st if stat.S_ISCHR(st.st_mode) else None


def private_nodes(inst: Instance, nodes: list) -> list:
    """Android's processes open the nodes it is given with their own uids, and stock opens the
    host's to all for that (chmod 777: the host's GPU, dma-heaps for every local user). Each gets a
    node of the instance's own instead, open to all inside the container only; binderfs nodes
    stay (binder finds its device through binderfs), as do SHARED_NODES."""
    ddir = os.path.join(inst.lxc_dir, "dev")
    shutil.rmtree(ddir, ignore_errors=True)
    os.makedirs(ddir, mode=0o700)
    out = []
    for line in nodes:
        e = mount_entry(line)
        st = _char_dev(e[0]) if e and e[0].startswith("/dev/") else None
        if st is None or e[0] in SHARED_NODES or e[0].startswith(binder.BINDERFS + "/"):
            out.append(line)
            continue
        own = os.path.join(ddir, e[0][len("/dev/"):].replace("/", "_"))
        try:
            os.mknod(own, stat.S_IFCHR | 0o666, st.st_rdev)
            os.chmod(own, 0o666)            # past the umask
        except OSError as err:
            # never fall back to opening the host's node to every user on the machine
            raise RuntimeError("can't make the device its own copy of {} in {} ({}): is that disk mounted "
                               "nodev?".format(e[0], ddir, err))
        out.append("lxc.mount.entry = " + " ".join([own] + e[1:]))
    return out


def device_rules(nodes: list) -> str:
    """The device cgroup: everything denied, then BASE_DEVICES and each node of nodes."""
    allow = list(BASE_DEVICES)
    for line in nodes:
        e = mount_entry(line)
        if not e or not e[0].startswith("/"):
            continue
        try:
            st = os.stat(e[0])
        except OSError:
            continue
        kind = "c" if stat.S_ISCHR(st.st_mode) else "b" if stat.S_ISBLK(st.st_mode) else None
        if kind:
            allow.append("{} {}:{}".format(kind, os.major(st.st_rdev), os.minor(st.st_rdev)))
    lines = ["lxc.cgroup2.devices.deny = a"]
    lines += ["lxc.cgroup2.devices.allow = {} rwm".format(d) for d in dict.fromkeys(allow)]
    return "\n".join(lines) + "\n"


def set_device_permissions() -> None:
    """The HWC's sw_sync: a debugfs file (debugfs is root's alone on the host). Device nodes are
    the instance's own (private_nodes)."""
    for p in DEVICE_NODES:
        if os.path.exists(p) and not stat.S_ISCHR(os.stat(p).st_mode):
            os.chmod(p, 0o666)


def renamed_profile(text: str, stock_name: str, names: dict) -> str:
    """A stock profile with its own name and the profile names it refers to (in transitions,
    stacks and peers) replaced as names gives them. Only whole names: never a path such as
    /system/bin/adbd or an include such as <local/adbd>."""
    if "profile {} ".format(stock_name) not in text:
        raise RuntimeError("unexpected AppArmor profile " + stock_name)
    label = re.compile(r"(?<![\w/.-])({})(?![\w.-])".format("|".join(map(re.escape, sorted(names, key=len, reverse=True)))))
    return label.sub(lambda m: names[m.group(1)], text)


def apparmor_profile(text: str, stock_name: str, helpers: Optional[dict] = None) -> str:
    """Stock Waydroid's container profile under our name, denying writes to sysfs uevent files.
    WayDroid-ATV's ueventd (16, 17) mounts its own read-write sysfs and writes "add" into every
    device's uevent file at boot: the kernel replays those events on the host, where the desktop
    re-adds its GPUs and input devices (GNOME can crash on it). Android needs only the nodes the
    container config binds, and apexd's other sysfs writes stay allowed. helpers: the stock app
    and adbd profiles loaded under our names (APPARMOR_HELPERS), referred to by those."""
    text = renamed_profile(text, stock_name, dict(helpers or {}, **{stock_name: APPARMOR_PROFILE}))
    return text.replace("{\n", "{\n  deny /**/uevent w,\n", 1)


def load_apparmor_profile() -> Optional[str]:
    """Our profile's name once loaded; None without AppArmor or stock Waydroid's profile."""
    name = stock.tools().helpers.lxc.LXC_APPARMOR_PROFILE
    if not apparmor_profile_loaded(name):
        return None
    stock_helpers = {}
    for helper in APPARMOR_HELPERS:
        try:
            with open(os.path.join("/etc/apparmor.d", helper)) as f:
                stock_helpers[helper] = f.read()
        except OSError:
            pass                    # not there: the container's transitions keep the stock name
    if not all("profile {} ".format(h) in t for h, t in stock_helpers.items()):
        stock_helpers = {}          # one we don't know the shape of: use the stock ones
    helpers = {h: APPARMOR_HELPERS[h] for h in stock_helpers}
    names = dict(helpers, **{name: APPARMOR_PROFILE})
    with open(os.path.join("/etc/apparmor.d/lxc", name)) as f:
        text = apparmor_profile(f.read(), name, helpers)
    for helper, helper_text in stock_helpers.items():
        text += "\n" + renamed_profile(helper_text, helper, names)
    try:
        with open(APPARMOR_FILE) as f:
            # loaded this boot (the file is on tmpfs) and unchanged: skip the parser, slow under pin_lock
            if f.read() == text and apparmor_profile_loaded(APPARMOR_PROFILE):
                return APPARMOR_PROFILE
    except OSError:
        pass
    write_atomic(APPARMOR_FILE, text)
    try:
        run(["apparmor_parser", "--replace", "--skip-cache", APPARMOR_FILE])
    except (CommandError, OSError) as e:
        # this system's parser won't take ours: the device still starts, under stock Waydroid's
        log.warning("AppArmor: can't load %s (%s): using %s", APPARMOR_PROFILE, e, name)
        return name
    return APPARMOR_PROFILE


LOOP_DEVICES = 256


def loop_entries() -> list:
    """Android 14 to 17's apexd mounts its APEXes through loop devices: the container gets
    loop-control and the host's loop nodes, at /dev/block/loopN where apexd looks for them.
    The kernel makes a node only once its device is used, so missing ones are made here."""
    # ponytail: shares every host loop device with the (already privileged) container;
    # a dedicated range needs loop numbers apexd doesn't pick itself
    entries = ["lxc.mount.entry = /dev/loop-control dev/loop-control none bind,create=file 0 0"]
    for n in range(LOOP_DEVICES):
        node = "/dev/loop{}".format(n)
        if not os.path.exists(node):
            os.mknod(node, 0o660 | stat.S_IFBLK, os.makedev(7, n))
        entries.append("lxc.mount.entry = {} dev/block/loop{} none bind,create=file 0 0".format(node, n))
    return entries


def ensure_videodev() -> None:
    """Android 17's ueventd aborts when /sys/class/video4linux is missing; loading videodev
    (no device needed) creates it."""
    if not os.path.isdir("/sys/class/video4linux"):
        run(["modprobe", "videodev"], check=False)
    if not os.path.isdir("/sys/class/video4linux"):
        raise RuntimeError("Android 17 needs the kernel's videodev module (/sys/class/video4linux)")


OVERCOMMIT = "/proc/sys/vm/overcommit_memory"


def ensure_overcommit() -> None:
    """Android's init.rc sets overcommit_memory to 1, but the container can't write /proc/sys and
    the setting is host-wide. Under the host's heuristic 0, Unreal Engine's 48 GB mmap at load
    fails and the game aborts. A strict 2 is the admin's choice and stays."""
    try:
        if read_text(OVERCOMMIT).strip() == "0":
            with open(OVERCOMMIT, "w") as f:
                f.write("1")
            log.info("vm.overcommit_memory set to 1, as Android's init does")
    except OSError as e:
        log.warning("vm.overcommit_memory left as is: %s", e)
