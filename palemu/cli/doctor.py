# SPDX-License-Identifier: GPL-3.0-or-later
"""`palemu doctor`: check what devices need of the host, and say what's missing."""
import os
import re
import shutil
import subprocess
import sys
from ctypes.util import find_library

from .. import gpu, paths, stock
from ..client import Daemon, DaemonError
from ..instance import Instance, list_ids
from .common import FIREWALL_HINT

# kernel modules some Android versions need: (module, what needs it)
MODULES = (("videodev", "Android 17"), ("squashfs", "Android 15's image"), ("erofs", "Android 16 and 17's images"))


class Report:
    """Prints each check as [ok] or [!!], and what is worth knowing but no fault as [--]; ok stays
    True until a check fails."""

    def __init__(self):
        self.failed = 0

    @property
    def ok(self) -> bool:
        return not self.failed

    def check(self, cond, good: str, bad: str) -> None:
        print(("  [ok]   " + good) if cond else ("  [!!]   " + bad))
        self.failed += not cond

    def note(self, text: str) -> None:
        print("  [--]   " + text)

    def summary(self) -> str:
        if self.ok:
            return "Everything Palemu needs is here."
        return "{} to fix: the line{} marked [!!] above.".format(
            "1 thing" if self.failed == 1 else "{} things".format(self.failed), "" if self.failed == 1 else "s")


def run_checks() -> Report:
    """Every check, printed, with what they come to, in plain words, at the end."""
    r = Report()
    _palemu(r)
    _stock(r)
    _host_tools(r)
    _desktop(r)
    _graphics(r)
    _kernel(r)
    _daemon(r)
    print("\n" + r.summary())
    return r


def cmd_doctor(o) -> None:
    sys.exit(0 if run_checks().ok else 1)


def _palemu(r: Report) -> None:
    from .. import __version__, updates
    newer = updates.known()
    r.note("Palemu {}".format(__version__) + ("; {} is out: palemu update".format(newer) if newer else ""))


def _stock(r: Report) -> None:
    try:
        v = stock.version()
        r.check(stock.check_version() is None, "stock Waydroid " + v, stock.check_version() or "")
    except RuntimeError as e:
        r.check(False, "", str(e))
    r.check(os.path.exists("/dev/binderfs/binder-control"), "binderfs mounted",
            "binderfs not mounted (daemon mounts it on start)")
    shipped = os.path.isfile(paths.GBINDER_LIB)
    r.check("aidl6" in stock.known_sm_protocols(),
            "libgbinder ({}) speaks Android 15-17's protocols".format("shipped" if shipped else "system"),
            "libgbinder lacks Android 15-17's protocols: apps can't be installed there "
            "(run packaging/build-libgbinder.sh, then scripts/install.sh)")


def _host_tools(r: Report) -> None:
    r.check(os.path.exists("/sys/fs/cgroup/cgroup.controllers"), "cgroup v2", paths.CGROUP_V2_NEEDED)
    r.check(shutil.which("lxc-start"), "LXC installed", "LXC not installed")
    r.check(shutil.which("dnsmasq"), "dnsmasq installed", "dnsmasq not installed")
    r.check(shutil.which("openssl"), "openssl installed",
            "openssl missing: apps with web content can crash on Android 16 and 17")


def _desktop(r: Report) -> None:
    if not os.environ.get("WAYLAND_DISPLAY") and os.environ.get("DISPLAY"):
        r.check(shutil.which("weston"), "X11 session: devices open in a Weston window",
                "X11 session: install weston to run devices")
        r.check(shutil.which("xclip"), "xclip installed", "xclip missing: no clipboard sharing")
    else:
        r.check(os.environ.get("WAYLAND_DISPLAY"), "Wayland session", "WAYLAND_DISPLAY not set")
        r.check(shutil.which("wl-copy"), "wl-clipboard installed", "wl-clipboard missing: no clipboard sharing")
    _gamepads(r)
    have = [t for t in ("ffmpeg", "pactl") if shutil.which(t)]
    r.check(len(have) == 2, "ffmpeg and pactl installed (screen recording with sound)",
            "screen recording needs ffmpeg and pactl (pulseaudio-utils / libpulse): missing "
            + " and ".join(t for t in ("ffmpeg", "pactl") if t not in have))
    r.check(_has_map(), "libshumate installed (the Location window's map)",
            "the Location window has no map without libshumate (gir1.2-shumate-1.0 / libshumate)")


def _has_map() -> bool:
    try:
        import gi
        gi.require_version("Shumate", "1.0")
        return True
    except (ImportError, ValueError):
        return False


def _gamepads(r: Report) -> None:
    """Pads only show when there are any: none plugged in is no fault."""
    from ..session.proxy import gamepad
    pads = gamepad.joysticks()
    if pads:
        locked = gamepad.unreadable_joysticks()
        r.check(not locked, "{} gamepad{} readable".format(len(pads), "" if len(pads) == 1 else "s"),
                "gamepad{} not readable by you: {} (log in at the machine, or add yourself to the "
                "input group)".format("" if len(locked) == 1 else "s", ", ".join(locked)))


def _graphics(r: Report) -> None:
    node = gpu.host_gpu()
    on_nvidia = gpu.nvidia_display() or (not node and any(g.driver == "nvidia" for g in gpu.gpus()))
    if on_nvidia:
        where = "the desktop is on NVIDIA" if gpu.nvidia_display() else "no GPU shows the desktop"
        on = "NVIDIA" if gpu.vkms_supported() else "the CPU until the kernel is 6.19 or newer"
        r.check(os.path.exists("/dev/nvidiactl"), where + ": devices render on {} (Graphics: auto)".format(on),
                where + ", and NVIDIA's proprietary driver is missing: devices render in software")
        r.check(find_library("epoxy") and find_library("gbm"),
                "libepoxy and libgbm (NVIDIA's renderer, other GPUs' frames)",
                "libepoxy or libgbm missing: NVIDIA's renderer can't run, nor another GPU's frames show")
    else:
        r.check(True, "devices render on {} (Graphics: auto)".format(node) if node else
                "no usable GPU: devices render in software", "")
    for g in gpu.gpus():
        r.check(True, "{} ({}): config <id> set gpu {}".format(g.label, g.driver, g.pci), "")
    # the hidden device NVIDIA's path, and Android 14 and 17 without a GPU, draw into: a fault only
    # where devices would use it
    if modules_replaced(os.uname().release):
        return                  # can't be told before a restart: _kernel says so
    if gpu.vkms_supported():
        r.check(True, "vkms module with configfs (rendering on NVIDIA, Android 14 and 17 in software)", "")
    elif on_nvidia:
        r.check(False, "", "no vkms module with configfs (Linux 6.19+): devices can't render on NVIDIA and "
                           "draw on the CPU; Android 14, 15 and 17 can't start")
    elif node:
        r.note("Linux before 6.19: Android 14 and 17 couldn't draw without a GPU. Yours is used, so nothing is missing")
    else:
        r.note("Linux before 6.19, and no usable GPU: Android 14, 15 and 17 can't start here; 11, 13 and 16 draw on the CPU")


def _kernel(r: Report) -> None:
    release = os.uname().release
    if modules_replaced(release):
        # each module would be reported missing, though the next start brings them all back
        r.check(False, "", "Linux was updated since this computer started: {} is still running, but its "
                           "modules are gone. Restart the computer".format(release))
    else:
        for mod, needs in MODULES:
            r.check(subprocess.run(["modinfo", mod], capture_output=True).returncode == 0,
                    "{} module ({})".format(mod, needs), "no {} module: {} can't run".format(mod, needs))
    r.check(kernel_shares(release), "Linux {} (the shared folder)".format(release),
            "Linux {}: the shared folder needs 5.19 or newer".format(release))


def modules_replaced(release: str, base: str = "/lib/modules") -> bool:
    """Whether the running kernel's modules are gone from the disk while another kernel's are there:
    Arch removes the old ones as it updates the kernel. (A kernel with everything built in has none
    either, and no other kernel's beside it.)"""
    def has(name: str) -> bool:
        return os.path.exists(os.path.join(base, name, "modules.dep"))
    try:
        return not has(release) and any(has(n) for n in os.listdir(base))
    except OSError:
        return False


def kernel_shares(release: str) -> bool:
    """Whether this kernel can mount the shared folder: id-mapped mounts on ext4, XFS and btrfs."""
    m = re.match(r"(\d+)\.(\d+)", release)
    return bool(m) and (int(m.group(1)), int(m.group(2))) >= (5, 19)


def dns_on_every_address(proc: str = "/proc/net") -> bool:
    """Whether a DNS server listens on all of this PC's addresses, devices' network included, where
    ours then can't (daemon/network.py's dns_port_taken)."""
    for name in ("tcp", "tcp6"):
        try:
            with open(os.path.join(proc, name)) as f:
                rows = [line.split() for line in f][1:]
        except OSError:
            continue
        for row in rows:
            address, _, port = row[1].partition(":")
            if port == "0035" and row[3] == "0A" and not address.strip("0"):      # 53, listening
                return True
    return False


def damaged_devices() -> list:
    """The numbers of devices whose settings file can't be read: no list shows them."""
    out = []
    try:
        for iid in list_ids():
            try:
                Instance.load(iid)
            except FileNotFoundError:
                pass                    # deleted meanwhile
            except Exception:  # noqa: BLE001
                out.append(iid)
    except OSError:
        pass
    return out


def _daemon(r: Report) -> None:
    try:
        info = Daemon().info()
    except DaemonError as e:
        return r.check(False, "", "daemon not reachable: {}".format(e))
    r.check(True, "daemon {} running".format(info["version"]), "")
    r.check(not info["warnings"], "no warnings", info["warnings"])
    for iid in damaged_devices():
        r.check(False, "", "device #{0}'s settings are damaged, so it can't be used or listed; its data is still in "
                           "{1}/{0}".format(iid, paths.INSTANCES_DIR))
    try:
        open_to = ["#" + i["id"] for i in Daemon().list() if i.get("agent") == "on"]
    except DaemonError:
        open_to = []
    if open_to:
        print("  [--]   AI agents may use (palemu mcp): " + " ".join(open_to))
    r.check(info["image"], "image store: " + (info["image"] or ""), "no image set yet: run 'palemu images update'")
    from ..netconfig import NetConfig
    cfg = NetConfig.load()
    bad = cfg.overlapping_routes()
    free = cfg.free_subnet() if bad and cfg.auto else None
    r.check(not dns_on_every_address(), "port 53 is free for devices' DNS",
            "another DNS server on this PC (Pi-hole, AdGuard Home, dnsmasq…) holds port 53 on every address: "
            "devices can't start. Set it to listen on its own addresses only, or stop it")
    r.check(not bad or free, "subnet {} is free".format(info["subnet"]) if not bad else
            "subnet {} is in use; devices move to {} when they next start".format(info["subnet"], free),
            "subnet overlaps: " + ", ".join(bad))
    r.check(not info.get("firewall"), "your firewall lets devices through (checked whenever devices start)",
            "your firewall blocks devices' network ({}). {}".format(info.get("firewall", "").replace("\n", "; "),
                                                                    FIREWALL_HINT))
