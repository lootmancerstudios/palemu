# SPDX-License-Identifier: GPL-3.0-or-later
"""The LXC configuration a start writes for a device: stock's, with our nodes and limits."""
import os
import platform
import shutil
from typing import Optional

from .. import catalog, lxcconfig, paths, stock
from ..files import write_atomic
from ..instance import Instance
from .battery import write_power_supply
from .cpus import cpu_count, enable_controllers, host_cores, host_cpus, write_cpuinfo
from .hostdev import device_rules, harden_nodes, load_apparmor_profile, loop_entries, mount_entry, private_nodes
from .util import log
from .wallpaper import SHARE_IN_ANDROID, share_dir, wallpaper_path


def stock_args(inst: Instance, config: Optional[str] = None):
    """The args stock Waydroid's tools take, for this instance (config: another config file)."""
    w = inst.cfg["waydroid"]
    return stock.make_args(
        inst.dir, config or inst.cfg_path,
        vendor_type=w.get("vendor_type", "MAINLINE"),
        arch=w.get("arch", platform.machine()),
        images_path=w.get("images_path", ""),
        system_ota=w.get("system_ota", "None"),
        vendor_ota=w.get("vendor_ota", "None"),
        BINDER_DRIVER=w["binder"], VNDBINDER_DRIVER=w["vndbinder"], HWBINDER_DRIVER=w["hwbinder"],
        BINDER_PROTOCOL=w.get("binder_protocol"), SERVICE_MANAGER_PROTOCOL=w.get("service_manager_protocol"),
    )
HIDDEN_HOST_PATHS = (
    "proc/acpi",
    "proc/asound",
    "proc/bus/pci",
    "proc/scsi",
    "proc/sys/dev",
    "sys/class/power_supply",
    "sys/class/thermal",
    "sys/devices/virtual/dmi",
    "sys/module",
)
# A locked, verified phone: init exports androidboot.* as ro.boot.* (the host's own command line has none)
CMDLINE = ("androidboot.verifiedbootstate=green androidboot.flash.locked=1 "
           "androidboot.vbmeta.device_state=locked androidboot.veritymode=enforcing\n")


def write_lxc_config(inst: Instance, net, cpus_busy=(), render: tuple = ("gpu", None)) -> None:
    """render: (gpu mode, Android's DRM node or None), see render_for."""
    a = stock_args(inst)
    cpuset = inst.get("cpuset")
    if cpuset == "all":
        cpuset = ""
    else:
        cpus = host_cpus()  # also enables the cpuset controller, which a set cpuset needs too
        if inst.get("cpus") and not cpuset:
            cpuset = lxcconfig.pick_cpus(inst.get("cpus"), cpus, cpus_busy, host_cores(cpus))
    limits = lxcconfig.cgroup_limits(inst.get("cpus"), cpuset, inst.get("memory"))
    if limits:
        enable_controllers()
    text = lxcconfig.build_config(
        stock.lxc_snippets(),
        rootfs=inst.rootfs, lxc_dir=inst.lxc_dir, bridge=net.cfg.bridge, mac=inst.mac,
        veth=inst.veth, uts_name="palemu-" + inst.id.replace("_", "-"), arch=platform.machine(),
        kernel_release=platform.release(), pidlimit_hook=paths.PIDLIMIT_SCRIPT,
        apparmor_profile=load_apparmor_profile(),
        poststop_hook=paths.POSTSTOP_SCRIPT,
        netup_hook=paths.NET_UP_SCRIPT if net.cfg.isolate else None, limits=limits)
    shutil.copy(stock.seccomp_profile(), os.path.join(inst.lxc_dir, "waydroid.seccomp"))
    nodes = stock.tools().helpers.lxc.generate_nodes_lxc_config(a)
    if catalog.get(inst.get("android"), "loop") and inst.index != 0:
        nodes += loop_entries()
    mode, node = render
    if node or mode != "gpu":   # only the one picked: minigbm takes the first DRM device it can use
        nodes = [n for n in nodes if "= /dev/dri/" not in n]
    if node:
        nodes.append("lxc.mount.entry = {} {} none bind,create=file 0 0".format(node, node[1:]))
    cpuinfo = write_cpuinfo(inst, cpu_count(inst, cpuset))
    nodes.append("lxc.mount.entry = {} proc/cpuinfo none bind 0 0".format(cpuinfo))
    cmdline = os.path.join(inst.dir, "cmdline")
    write_atomic(cmdline, CMDLINE)
    nodes.append("lxc.mount.entry = {} proc/cmdline none bind 0 0".format(cmdline))
    for p in HIDDEN_HOST_PATHS:
        nodes.append("lxc.mount.entry = tmpfs {} tmpfs nosuid,nodev,noexec,size=4k,mode=755,optional 0 0".format(p))
    # over the hidden one: a full battery on mains power (battery.py)
    nodes.append("lxc.mount.entry = {} sys/class/power_supply none bind,ro,nosuid,nodev,noexec,optional 0 0".format(
        write_power_supply(inst)))
    if os.path.exists(wallpaper_path(inst)):
        if any((mount_entry(n) or [None, None])[1] == SHARE_IN_ANDROID for n in nodes):
            log.warning("%s: no wallpaper: /%s is stock's here", inst.id, SHARE_IN_ANDROID)
        else:
            nodes.append("lxc.mount.entry = {} {} none bind,ro,optional 0 0".format(
                share_dir(inst), SHARE_IN_ANDROID))
    nodes = private_nodes(inst, harden_nodes(nodes))
    write_atomic(os.path.join(inst.lxc_dir, "config_nodes"), "\n".join(nodes) + "\n")
    write_atomic(os.path.join(inst.lxc_dir, "config"), text + device_rules(nodes))
    session = os.path.join(inst.lxc_dir, "config_session")
    if not os.path.exists(session):
        write_atomic(session, "")
