# SPDX-License-Identifier: GPL-3.0-or-later
"""CPUs: the cgroup controllers limits need, pinning devices to cores, and the ARM cpuinfo.

Emulator checks read /proc/cpuinfo for intel, amd or hypervisor, so each device sees an ARM64
phone's instead (lxcconf.py binds it, fixes.py puts it over Houdini's templates).
"""
import math
import os
import threading

from .. import lxcconfig, paths
from ..files import write_atomic
from ..instance import Instance
from .util import log, read_text


# Held from reading the other instances' pins to writing this one's, so parallel starts
# see each other's picks
pin_lock = threading.Lock()


def enable_controllers() -> None:
    """An instance's cpu.max and memory.high need these controllers for the root cgroup's
    children: systemd enables them, OpenRC doesn't, and lxc-start fails without them. Enabling
    one changes no other cgroup's limits."""
    for c in ("cpu", "memory"):
        try:
            if c not in read_text("/sys/fs/cgroup/cgroup.subtree_control").split():
                with open("/sys/fs/cgroup/cgroup.subtree_control", "w") as f:
                    f.write("+" + c)
        except OSError as e:
            log.warning("cannot enable the cgroup %s controller: %s", c, e)


def host_cpus() -> list:
    """CPUs the containers' cgroups (children of the root one) can be pinned to, without the
    isolated ones (isolcpus=: no load balancing there); [] when the cpuset controller can't be
    enabled for them, so no pin is written that would fail the start."""
    try:
        # systemd enables it on most hosts; enabling it changes no other cgroup's CPUs
        if "cpuset" not in read_text("/sys/fs/cgroup/cgroup.subtree_control").split():
            with open("/sys/fs/cgroup/cgroup.subtree_control", "w") as f:
                f.write("+cpuset")
        cpus = lxcconfig.parse_cpus(read_text("/sys/fs/cgroup/cpuset.cpus.effective"))
    except OSError as e:
        log.warning("no cgroup v2 cpuset controller (%s): CPU-limited instances can't be pinned "
                    "and may stall under load", e)
        return []
    try:
        isolated = lxcconfig.parse_cpus(read_text("/sys/devices/system/cpu/isolated"))
    except (OSError, ValueError):
        isolated = []
    return [c for c in cpus if c not in isolated]


def host_cores(cpus: list) -> dict:
    """CPU -> the CPUs of its physical core (SMT threads)."""
    cores = {}
    for c in cpus:
        try:
            cores[c] = lxcconfig.parse_cpus(read_text(
                "/sys/devices/system/cpu/cpu{}/topology/thread_siblings_list".format(c)))
        except (OSError, ValueError):
            pass
    return cores


def pinned_cpus(inst: Instance) -> list:
    """CPUs an instance was pinned to at its last start ([] = not pinned)."""
    try:
        with open(os.path.join(inst.lxc_dir, "config")) as f:
            return lxcconfig.config_cpuset(f)
    except (OSError, ValueError):
        return []


CPUINFO_FEATURES = ("fp asimd evtstrm aes pmull sha1 sha2 crc32 atomics fphp asimdhp cpuid asimdrdm "
                    "jscvt fcma lrcpc dcpop sha3 sm3 sm4 asimddp sha512 asimdfhm dit uscat ilrcpc "
                    "flagm ssbs sb paca pacg dcpodp flagm2 frint")
# Houdini sets ARM code's HWCAPs from its /system/etc templates' Features line, copied into a
# 128-byte stack buffer: a longer line aborts it (0xdead1001) in apps that read them (AppGuard).
# Its own templates' lists: what it translates.
HOUDINI_FEATURES = {
    "cpuinfo.arm.txt": "neon vfp half thumb fastmult edsp vfpv3 vfpv4 idiva idivt tls aes sha1 sha2 crc32",
    "cpuinfo.arm64.txt": "fp asimd aes pmull sha1 sha2 crc32 atomics",
}
CPUINFO_CORE = (
    "processor\t: {n}\n"
    "BogoMIPS\t: 38.40\n"
    "Features\t: {features}\n"
    "CPU implementer\t: 0x41\n"
    "CPU architecture: 8\n"
    "CPU variant\t: 0x2\n"
    "CPU part\t: 0xd46\n"
    "CPU revision\t: 0\n\n"
)
CPUINFO_FOOTER = "Hardware\t: Qualcomm Technologies, Inc SM8550\n"


def cpu_count(inst: Instance, cpuset: str = "") -> int:
    if cpuset:
        return max(1, len(lxcconfig.parse_cpus(cpuset)))
    try:
        # as many as pick_cpus pins for it: a part of a core is a whole one
        return max(1, math.ceil(float(inst.get("cpus"))))
    except ValueError:
        return 4


def cpuinfo_text(count: int, features: str = CPUINFO_FEATURES) -> str:
    return "".join(CPUINFO_CORE.format(n=n, features=features)
                   for n in range(max(1, count))) + CPUINFO_FOOTER


def write_cpuinfo(inst: Instance, count: int) -> str:
    """Fake ARM64 /proc/cpuinfo: emulator checks scan the host's for intel, amd or hypervisor."""
    path = os.path.join(inst.dir, "cpuinfo")
    write_atomic(path, cpuinfo_text(count))
    return path


# -- eco mode: a device in the background gets a smaller share, live --------------------------

ECO_WEIGHT, NORMAL_WEIGHT = 20, 100     # cpu.weight (cgroup v2: 1-10000, 100 by default)
PERIOD = 100000                         # µs, as lxcconfig.cgroup_limits writes cpu.max


def cgroup_dir(iid: str, root: str = "/sys/fs/cgroup") -> str:
    return os.path.join(root, "lxc.payload." + paths.container_name(iid))


def set_background(iid: str, cpus: str, background: bool, root: str = "/sys/fs/cgroup") -> None:
    """A running device's CPU share: in the background a fifth of the weight and at most half its
    cores (one at least, but never more than its limit); back in front, its own limit again. A new
    start writes a fresh cgroup, so nothing outlives the device's run."""
    d = cgroup_dir(iid, root)
    try:
        n = float(cpus or 0)
    except ValueError:
        n = 0.0
    if background:
        quota = max(min(n, 1.0), n / 2) if n else max(1.0, (os.cpu_count() or 2) / 2)
        cpu_max = "{} {}".format(int(quota * PERIOD), PERIOD)
    else:
        cpu_max = "{} {}".format(max(1000, int(n * PERIOD)), PERIOD) if n else "max {}".format(PERIOD)
    for name, value in (("cpu.weight", ECO_WEIGHT if background else NORMAL_WEIGHT), ("cpu.max", cpu_max)):
        with open(os.path.join(d, name), "w") as f:
            f.write(str(value))
