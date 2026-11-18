# SPDX-License-Identifier: GPL-3.0-or-later
"""Per-instance container lifecycle (root).

Mirrors stock ``container_manager.do_start``/``stop`` with per-instance
paths. Callers hold the instance lock.
"""
import configparser
import contextlib
import glob
import hashlib
import os
import platform
import pwd
import select
import shutil
import signal
import stat
import struct
import subprocess
import threading
import time

import dbus
import dbus.service

from .. import catalog, devices, gpu, lxcconfig, paths, stock, stockctl
from ..instance import PROTECTED_PROP_RE, Instance
from . import armtrans, binder, images, magisk, nvidia, storage, webview
from .util import (CommandError, apparmor_profile_loaded, attach, beneath, bind, bind_file, bind_mount, chown_tree_top,
                   container_pid, guard_mount, is_mount, log, lxc_state, mount_image, mount_overlay, open_beneath,
                   open_in_container, run, stage_dir, stage_socket, umount_tree)

DEVICE_NODES = [
    "/dev/ashmem", "/dev/sw_sync", "/sys/kernel/debug/sync/sw_sync",
    "/dev/Vcodec", "/dev/MTK_SMI", "/dev/mdp_sync", "/dev/mtk_cmdq",
    "/dev/graphics", "/dev/pvr_sync", "/dev/ion",
]


def stock_args(inst, config=None):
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


STOCK_UNIT = "waydroid-container.service"
STOCK_WAS_ACTIVE = os.path.join(paths.RUN_DIR, "stock-was-active")  # release_stock starts it again
STOCK_BUS_NAME = "id.waydro.Container"
RUNIT_DIRS = ("/run/runit/service", "/var/service", "/etc/service", "/service")    # Artix, Void, others
_stock_name = []    # without systemd: our hold on STOCK_BUS_NAME while #0 runs (hold_stock)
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
GRAPHICS_PROPS = ("ro.hardware.gralloc", "ro.hardware.egl", "ro.hardware.vulkan")
APPARMOR_PROFILE = "lxc-waydroid-manager"   # lxc-start may only switch to lxc-* profiles
APPARMOR_FILE = os.path.join(paths.RUN_DIR, "apparmor-profile")
# mov edi, PR_SET_NO_NEW_PRIVS; mov esi, 1 (x86_64), in Waydroid's first-stage init on Android 16+
INIT_NNP = bytes.fromhex("bf26000000be01000000")
# The newer images' vendor init, which sets the Dalvik heap for the RAM it sees
WAYDROID_INIT_EXEC = b"    exec -- /vendor/bin/waydroid-init\n"
# A zygote that restarts after boot reads hide_emulator_props' values (no native bridge, ARM-only
# ABI lists), and the instance loses its network too. Only a full boot brings them back; the
# daemon starts Android again after a reboot.
ZYGOTE_RESTART_RC = """on property:sys.boot_completed=1 && property:init.svc.zygote=restarting
    setprop sys.powerctl reboot,zygote
"""
# ponytail: only inspected x86_64 builds before upstream bb49e333f3ab; inspect new builds before adding pins.
# SHA-256 -> call's file offset.
HWC_NVIDIA_SHA = "2bac9ae23e4536a1e2a5ea36be25e07d3430e64cfe53668c3ffa5124ec715d24"
HWC_THREADPOOL_CALLS = {
    "7b84d9fafffd52eae8b3f5432edaeeca751effdbca0fe02dc6c860c7826502da": 0x3b56d,  # 11
    "34a0ab934e0fb83ed1f7b290dd52c0a1073e6458c408f1f8463cbfa477005a51": 0x42a3d,  # 13
    HWC_NVIDIA_SHA: 0x4e010,  # 11/13 NVIDIA
    "bf39b3fcec73945909c4057aa44dbed0340a7a106b50182f1a114295cf646152": 0x3feae,  # 14
    "4109935a746069db0eee6268ec9ed2e87688a29647b4a9bc4f4a582102c3dc64": 0x3d37d,  # 15
    "9908498c71cbe8e52ec4bc4b532ebebcd6f55c0342590ecb63358c240757b931": 0x3d57d,  # 16
}


# Private sync queue for the pinned Android 11/13 NVIDIA HWC (scripts/patches/hwc-roundtrip.S).
HWC_NVIDIA_ROUNDTRIP = bytes.fromhex(
    "48 89 f3 49 89 fe c7 45 d4 00 00 00 00 e8 6d ef ff ff 49 89"
    "c4 48 85 c0 0f 84 bb 00 00 00 4c 89 f7 e8 e9 01 00 00 49 89"
    "c5 48 85 c0 0f 84 9f 00 00 00 48 89 c7 4c 89 e6 e8 72 02 00"
    "00 4c 89 ef 31 f6 48 8d 15 0e 92 03 00 b9 01 00 00 00 45 31"
    "c0 45 31 c9 31 c0 e8 a4 f6 ff ff 48 89 45 c0 4c 89 ef e8 c8"
    "02 00 00 4c 8b 6d c0 41 bf ff ff ff ff 4d 85 ed 74 37 4c 89"
    "ef 48 8d 35 47 a1 03 00 48 8d 55 d4 e8 b6 f2 ff ff 85 c0 78"
    "18 4c 89 f7 4c 89 e6 e8 07 03 00 00 41 89 c7 83 7d d4 00 75"
    "0c 85 c0 79 e8 4c 89 ef e8 92 f0 ff ff 4c 89 e7 e8 6a ed ff"
    "ff 45 85 ff 0f 88 1d 01 00 00 4c 89 f7 48 89 de e8 d6 0d 00"
    "00 41 89 c7 e9 0a 01 00 00 4c 89 e7 e8 46 ed ff ff 41 bf ff"
    "ff ff ff e9 f7 00 00 00"
)

# ANGLE's shader translator accepts GL_OES_EGL_image_external in ESSL 3.x shaders, as NVIDIA's
# drivers do; Unreal Engine on an NVIDIA renderer writes it (scripts/patches/angle-image-external.S).
# Edits per build: version table entry (where needed), cave, jmp to it, executable segment size.
# ponytail: 64-bit 15/16/17 only; 14's build is laid out differently, 11/13 use full13's ANGLE
# (vendor/lib64/egl, no symbols), 32-bit ANGLE (system/lib) is untouched; pin those when needed.
# SHA-256 -> ((file offset, new bytes), ...).
ANGLE_PATCHES = {
    "793f6b782801ab59590c3a0ae7948be3bbfa5297c7cb8bc43a0a3a385d6077e9": (  # 15
        (0xd9560, "d7d44000"),
        (0x59d180, "4588651a41807d19277537498b4e10488b71084883c1084889ca4885f67414807e192872084889f2488b36eb"
                   "ed488b7608ebe74839ca740a807a192875044488621a488b7dc8e9199ff4ff"),
        (0x4e70dc, "e99f600b000f1f00"),
        (0xd0, "cb51420000000000cb51420000000000"),
    ),
    "84163a53e8fd8c58a96351aa96d2d9b959868c219fcafc7211ef021951a410d8": (  # 16
        (0xd94f8, "37ef3e00"),
        (0x580990, "4588751a41807d19297538498b4c2410488b71084883c1084889ca4885f67414807e192a72084889f2488b36"
                   "ebed488b7608ebe74839ca740a807a192a75044488721a488b5dd0e98a80f4ff"),
        (0x4c8a5e, "e92d7f0b000f1f00"),
        (0xd0, "dc99400000000000dc99400000000000"),
    ),
    "e306d4cbdcafc0ea087124a46a710c030af813042f0f31a4051f27eed963d52e": (  # 17
        (0x590630, "44886b1a807b19287537498b4e10488b71084883c1084889ca4885f67414807e192972084889f2488b36ebed"
                   "488b7608ebe74839ca740a807a1929750444886a1a488b5dc8e95d8ef5ff"),
        (0x4e94cf, "e95c710a000f1f00"),
        (0xd0, "7a664100000000007a66410000000000"),
    ),
}
# Berberis's ExecuteGuestCall in Android 11-16 aborts ("Guest call didn't restore sp") when a
# guest callback (e.g. Unity IL2CPP's signal/exception handler) returns with sp shifted; Android 17
# warns, restores state->cpu.r[sp] to expected_sp, and returns. Backport 17's behavior to 11-16.
# SHA-256 -> (file offset, new bytes).
NDK_TRANSLATION_PATCHES = {
    "37b56c2e542c4c1cf6a2743f58eea78fcd5bc33ddc000de1c5d26bb9c3be5ba4": (  # 11/13/14
        0x19345e, "4885db740748898b08010000ebbd"
    ),
    "3356392ec6ef54d9a1d200d17d090b306b1e6cec2c8264883b705f2531ab278d": (  # 15
        0x214451, "4885db740748898b08010000eb9a"
    ),
    "fbadc774c989534a567e6af8fd16d2c00727b1f1d9cc778bf538d6b59ed9776d": (  # 16
        0x355581, "4885db740748898b08010000eb91"
    ),
}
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


def _stock_stopped():
    if stockctl.container_state() != "STOPPED":
        raise RuntimeError("stock Waydroid is running; stop it first ('waydroid session stop')")


def _stock_service(action):
    """Stop or start stock's container service through OpenRC or runit when one of them runs it
    (they'd respawn it after a plain SIGTERM); False when neither does."""
    if os.path.isfile("/etc/init.d/waydroid-container") and shutil.which("rc-service"):
        if action == "stop" and run(["rc-service", "waydroid-container", "status"], check=False).returncode:
            return False    # not started by OpenRC: D-Bus activated
        return run(["rc-service", "waydroid-container", action], check=False).returncode == 0
    for d in RUNIT_DIRS:
        sv = os.path.join(d, "waydroid-container")
        if os.path.isdir(sv) and shutil.which("sv"):
            return run(["sv", action, sv], check=False).returncode == 0
    return False


def hold_stock():
    """Without systemd nothing masks stock's container service: hold its bus name instead while
    #0 runs. Its service and its D-Bus activation both use do_not_queue, so neither can start
    stock Waydroid on #0's data then. Its idle service is stopped first, as the mask would."""
    if _stock_name:
        return
    bus = dbus.SystemBus()
    if bus.name_has_owner(STOCK_BUS_NAME):
        _stock_stopped()    # its idle service may go, not a running container
        open(STOCK_WAS_ACTIVE, "w").close()
        if not _stock_service("stop"):
            daemon = dbus.Interface(bus.get_object("org.freedesktop.DBus", "/org/freedesktop/DBus"),
                                    "org.freedesktop.DBus")
            try:
                os.kill(int(daemon.GetConnectionUnixProcessID(STOCK_BUS_NAME)), signal.SIGTERM)
            except (dbus.exceptions.DBusException, ProcessLookupError):
                pass        # it just went
        deadline = time.monotonic() + 10
        while bus.name_has_owner(STOCK_BUS_NAME) and time.monotonic() < deadline:
            time.sleep(0.2)
    try:
        _stock_name.append(dbus.service.BusName(STOCK_BUS_NAME, bus, do_not_queue=True))
    except dbus.exceptions.NameExistsException:
        raise RuntimeError("stock Waydroid's container service didn't stop; stop it first") from None


def mount_stock_data(inst):
    """#0 runs on stock Waydroid's own data, bind-mounted in place (never copied or
    changed by us). Stock's container service is masked until #0 stops, so stock
    Waydroid can't boot the same data alongside it; the mask is --runtime, so a
    reboot clears it even if we never get to. Without systemd, hold_stock does that."""
    if not paths.systemd_booted():
        hold_stock()
    else:
        if run(["systemctl", "is-active", STOCK_UNIT], check=False).stdout.strip() == "active":
            open(STOCK_WAS_ACTIVE, "w").close()
        run(["systemctl", "mask", "--runtime", STOCK_UNIT])
        run(["systemctl", "stop", STOCK_UNIT], check=False)
    _stock_stopped()  # also catches a start between start()'s check and the mask
    umount_tree(inst.data_dir)
    fd = storage.open_stock_data(inst.owner_uid)
    try:
        bind_mount("/proc/self/fd/{}".format(fd), inst.data_dir)
    finally:
        os.close(fd)
    guard_mount(inst.data_dir)


def release_stock():
    """Undo mount_stock_data's mask (only if it is ours) or hold_stock's hold, and start stock's
    service again if it was running before."""
    if not paths.systemd_booted():
        _stock_name.clear()     # the BusName going releases the name
    elif run(["systemctl", "is-enabled", STOCK_UNIT], check=False).stdout.strip() != "masked-runtime":
        return
    else:
        run(["systemctl", "unmask", "--runtime", STOCK_UNIT], check=False)
    try:
        os.remove(STOCK_WAS_ACTIVE)
    except FileNotFoundError:
        return
    if paths.systemd_booted():
        run(["systemctl", "start", STOCK_UNIT], check=False)
    elif not _stock_service("start"):
        # its own Exec, as D-Bus would; no --print-reply: doesn't wait for it to start
        run(["dbus-send", "--system", "--type=method_call", "--dest=org.freedesktop.DBus", "/",
             "org.freedesktop.DBus.StartServiceByName", "string:" + STOCK_BUS_NAME, "uint32:0"], check=False)


def ensure_dirs(inst):
    # Only root and the owner's group may enter the instance directory: inside data/,
    # files belong to raw Android uids that can match other host users' uids.
    pw = pwd.getpwuid(inst.owner_uid)
    os.makedirs(inst.dir, exist_ok=True)
    os.chown(inst.dir, 0, pw.pw_gid, follow_symlinks=False)
    os.chmod(inst.dir, 0o710)
    for d in ("rootfs", "overlay/vendor", "overlay_rw/system", "overlay_rw/vendor",
              "overlay_work/system", "overlay_work/vendor"):
        os.makedirs(os.path.join(inst.dir, d), exist_ok=True)
    # Root only: Android (as root, with system_writable) writes these trees, and a setuid
    # binary in them must not be reachable by the owner, who may enter the instance directory.
    # Not nosuid mounts instead: that would also drop the file capabilities Android relies on.
    for d in ("rootfs", "overlay", "overlay_rw", "overlay_work"):
        p = os.path.join(inst.dir, d)
        if not is_mount(p):
            os.chmod(p, 0o700)
    os.makedirs(inst.lxc_dir, exist_ok=True)
    if not os.path.isdir(inst.data_dir):
        chown_tree_top(inst.data_dir, inst.owner_uid, pw.pw_gid, 0o771)


def guard_data(inst):
    """nosuid,nodev on the host's view of the instance's data (see util.guard_mount). #0's is
    stock Waydroid's, mounted by mount_stock_data."""
    if inst.index != 0 and os.path.isdir(inst.data_dir):
        guard_mount(inst.data_dir)


def wipe_overlay_rw(inst):
    for d in ("overlay_rw", "overlay_work"):
        shutil.rmtree(os.path.join(inst.dir, d), ignore_errors=True)


def stock_android():
    """The catalog version stock Waydroid's images are, or None (one Waydroid Manager doesn't
    offer, or not synced yet)."""
    sdk = images.read_cfg(images.current_id()).get("sdk", "")
    return catalog.key_for_sdk(int(sdk)) if sdk.isdigit() else None


def android_of(inst):
    """The catalog version an instance runs: #0 runs stock's images."""
    return stock_android() if inst.index == 0 else inst.get("android")


def runs_stock_android(inst):
    """Stock Waydroid's overlay, and what waydroid_script put there and in its properties (ARM
    translation), were made for stock's own Android version."""
    return android_of(inst) == stock_android()


def finish_setup(inst):
    """Images without a setup wizard of their own (MindTheGapps' is left out: it crashes):
    mark the device set up, or Google Play's check-in never happens."""
    for args in (("global", "device_provisioned", "1"), ("secure", "user_setup_complete", "1")):
        attach(inst.id, ["/system/bin/cmd", "settings", "put"] + list(args), check=False)


def select_image(inst, in_use):
    """Pick the image set the instance runs: #0 stock's, any other the newest of its Android
    version (downloaded first if there is none yet). in_use: see images.gc. Returns its directory."""
    key = inst.get("android")
    if inst.index != 0 and not images.latest(key):
        images.install(key)
    with images.lock:   # the set is recorded before a gc can see it unused
        cur = images.ensure_synced(in_use) if inst.index == 0 else images.latest(key)
        if inst.image_id != cur:
            if inst.image_id:
                log.info("%s: switching image set %s -> %s", inst.id, inst.image_id, cur)
            wipe_overlay_rw(inst)
            inst.cfg["instance"]["image_id"] = cur
            inst.cfg["waydroid"]["images_path"] = images.image_dir(cur)
            if inst.index == 0:
                stock_cfg = stock.load_stock_cfg()["waydroid"]
                for k in ("system_datetime", "vendor_datetime", "system_ota", "vendor_ota"):
                    if k in stock_cfg:
                        inst.cfg["waydroid"][k] = stock_cfg[k]
            inst.save()
    d = images.image_dir(cur)
    if not os.path.isfile(os.path.join(d, "system.img")):
        raise RuntimeError("image set {} is missing; run 'waydroid-manager images update'".format(cur))
    return d


# Held from reading the other instances' pins to writing this one's, so parallel starts
# see each other's picks
_pin_lock = threading.Lock()


def _read(path):
    with open(path) as f:
        return f.read()


def enable_controllers():
    """An instance's cpu.max and memory.high need these controllers for the root cgroup's
    children: systemd enables them, OpenRC doesn't, and lxc-start fails without them. Enabling
    one changes no other cgroup's limits."""
    for c in ("cpu", "memory"):
        try:
            if c not in _read("/sys/fs/cgroup/cgroup.subtree_control").split():
                with open("/sys/fs/cgroup/cgroup.subtree_control", "w") as f:
                    f.write("+" + c)
        except OSError as e:
            log.warning("cannot enable the cgroup %s controller: %s", c, e)


def host_cpus():
    """CPUs the containers' cgroups (children of the root one) can be pinned to, without the
    isolated ones (isolcpus=: no load balancing there); [] when the cpuset controller can't be
    enabled for them, so no pin is written that would fail the start."""
    try:
        # systemd enables it on most hosts; enabling it changes no other cgroup's CPUs
        if "cpuset" not in _read("/sys/fs/cgroup/cgroup.subtree_control").split():
            with open("/sys/fs/cgroup/cgroup.subtree_control", "w") as f:
                f.write("+cpuset")
        cpus = lxcconfig.parse_cpus(_read("/sys/fs/cgroup/cpuset.cpus.effective"))
    except OSError as e:
        log.warning("no cgroup v2 cpuset controller (%s): CPU-limited instances can't be pinned "
                    "and may stall under load", e)
        return []
    try:
        isolated = lxcconfig.parse_cpus(_read("/sys/devices/system/cpu/isolated"))
    except (OSError, ValueError):
        isolated = []
    return [c for c in cpus if c not in isolated]


def host_cores(cpus):
    """CPU -> the CPUs of its physical core (SMT threads)."""
    cores = {}
    for c in cpus:
        try:
            cores[c] = lxcconfig.parse_cpus(_read(
                "/sys/devices/system/cpu/cpu{}/topology/thread_siblings_list".format(c)))
        except (OSError, ValueError):
            pass
    return cores


def pinned_cpus(inst):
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
# A locked, verified phone: init exports androidboot.* as ro.boot.* (the host's own command line has none)
CMDLINE = ("androidboot.verifiedbootstate=green androidboot.flash.locked=1 "
           "androidboot.vbmeta.device_state=locked androidboot.veritymode=enforcing\n")


def cpu_count(inst, cpuset=""):
    if cpuset:
        return max(1, len(lxcconfig.parse_cpus(cpuset)))
    try:
        return max(1, int(round(float(inst.get("cpus")))))
    except ValueError:
        return 4


def cpuinfo_text(count, features=CPUINFO_FEATURES):
    return "".join(CPUINFO_CORE.format(n=n, features=features)
                   for n in range(max(1, count))) + CPUINFO_FOOTER


def write_cpuinfo(inst, count):
    """Fake ARM64 /proc/cpuinfo: emulator checks scan the host's for intel, amd or hypervisor."""
    path = os.path.join(inst.dir, "cpuinfo")
    _write(path, cpuinfo_text(count))
    return path


def write_lxc_config(inst, net, cpus_busy=(), render=("gpu", None)):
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
        veth=inst.veth, uts_name="waydroid-" + inst.id.replace("_", "-"), arch=platform.machine(),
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
    _write(cmdline, CMDLINE)
    nodes.append("lxc.mount.entry = {} proc/cmdline none bind 0 0".format(cmdline))
    for p in HIDDEN_HOST_PATHS:
        nodes.append("lxc.mount.entry = tmpfs {} tmpfs nosuid,nodev,noexec,size=4k,mode=755,optional 0 0".format(p))
    if os.path.exists(wallpaper_path(inst)):
        if any((_entry(n) or [None, None])[1] == SHARE_IN_ANDROID for n in nodes):
            log.warning("%s: no wallpaper: /%s is stock's here", inst.id, SHARE_IN_ANDROID)
        else:
            nodes.append("lxc.mount.entry = {} {} none bind,ro,optional 0 0".format(
                share_dir(inst), SHARE_IN_ANDROID))
    nodes = private_nodes(inst, harden_nodes(nodes))
    _write(os.path.join(inst.lxc_dir, "config_nodes"), "\n".join(nodes) + "\n")
    _write(os.path.join(inst.lxc_dir, "config"), text + device_rules(nodes))
    session = os.path.join(inst.lxc_dir, "config_session")
    if not os.path.exists(session):
        _write(session, "")


def _write(path, text, mode=0o644):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        f.write(text)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


# Android's root is read-only: the wallpaper's directory is bound on vendor_extra, an empty one
# stock uses only for the host's /vendor on Halium phones (never on a PC: MAINLINE)
SHARE_IN_ANDROID = "vendor_extra"
WALLPAPER_IN_ANDROID = SHARE_IN_ANDROID + "/wallpaper"
WALLPAPER_MAX = 20 << 20
IMAGE_MAGIC = (b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n")      # JPEG, PNG


def share_dir(inst):
    return os.path.join(inst.dir, "share")


def wallpaper_path(inst):
    return os.path.join(share_dir(inst), "wallpaper")


def set_wallpaper(inst, src_fd):
    """The instance's default wallpaper from an open image (a JPEG or PNG the user passed), or
    none with src_fd None. Kept root-owned in the instance's directory and bound read-only into
    Android at its next start (write_lxc_config, write_props)."""
    path = wallpaper_path(inst)
    if src_fd is None:
        with contextlib.suppress(FileNotFoundError):
            os.remove(path)
        return
    with os.fdopen(src_fd, "rb", closefd=False) as f:
        data = f.read(WALLPAPER_MAX + 1)
    if len(data) > WALLPAPER_MAX:
        raise ValueError("the image is over {} MB".format(WALLPAPER_MAX >> 20))
    if not data.startswith(IMAGE_MAGIC):
        raise ValueError("the wallpaper must be a JPEG or PNG image")
    os.makedirs(share_dir(inst), mode=0o755, exist_ok=True)
    os.chmod(share_dir(inst), 0o755)
    _write_bytes(path, data, 0o644)


def _write_bytes(path, data, mode):
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def _entry(line):
    """'lxc.mount.entry = SRC DEST ...' -> [SRC, DEST, ...]; None for other lines."""
    key, sep, val = line.partition("=")
    return val.split() if sep and key.strip() == "lxc.mount.entry" else None


def harden_nodes(nodes):
    """Stock's node entries without DROPPED_NODES, and with only debugfs's sync directory (the
    HWC's sw_sync) instead of all of the host's debugfs, which Android's root could write."""
    out = []
    for line in nodes:
        e = _entry(line)
        src = e[0] if e else ""
        if any(src.startswith(d) for d in DROPPED_NODES):
            continue
        if src == "/sys/kernel/debug":
            out.append("lxc.mount.entry = tmpfs sys/kernel/debug tmpfs nosuid,nodev,noexec,size=4k,mode=755,optional 0 0")
            out.append("lxc.mount.entry = /sys/kernel/debug/sync sys/kernel/debug/sync none bind,create=dir,optional 0 0")
            continue
        out.append(line)
    return out


def _char_dev(path):
    try:
        st = os.stat(path)
    except OSError:
        return None
    return st if stat.S_ISCHR(st.st_mode) else None


def private_nodes(inst, nodes):
    """Android's processes open the nodes it is given with their own uids, and stock opens the
    host's to all for that (chmod 777: the host's GPU, dma-heaps for every local user). Each gets a
    node of the instance's own instead, open to all inside the container only; binderfs nodes
    stay (binder finds its device through binderfs), as do SHARED_NODES."""
    ddir = os.path.join(inst.lxc_dir, "dev")
    shutil.rmtree(ddir, ignore_errors=True)
    os.makedirs(ddir, mode=0o700)
    out = []
    for line in nodes:
        e = _entry(line)
        st = _char_dev(e[0]) if e and e[0].startswith("/dev/") else None
        if st is None or e[0] in SHARED_NODES or e[0].startswith(binder.BINDERFS + "/"):
            out.append(line)
            continue
        own = os.path.join(ddir, e[0][len("/dev/"):].replace("/", "_"))
        try:
            os.mknod(own, stat.S_IFCHR | 0o666, st.st_rdev)
            os.chmod(own, 0o666)            # past the umask
        except OSError as err:              # a nodev /var/lib: the host's node, opened to all
            log.warning("%s: no node of its own for %s (%s): opening the host's", inst.id, e[0], err)
            os.chmod(e[0], st.st_mode | 0o666)
            out.append(line)
            continue
        out.append("lxc.mount.entry = " + " ".join([own] + e[1:]))
    return out


def device_rules(nodes):
    """The device cgroup: everything denied, then BASE_DEVICES and each node of nodes."""
    allow = list(BASE_DEVICES)
    for line in nodes:
        e = _entry(line)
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


def set_device_permissions():
    """The HWC's sw_sync: a debugfs file (debugfs is root's alone on the host). Device nodes are
    the instance's own (private_nodes)."""
    for p in DEVICE_NODES:
        if os.path.exists(p) and not stat.S_ISCHR(os.stat(p).st_mode):
            os.chmod(p, 0o666)


def apparmor_profile(text, stock_name):
    """Stock Waydroid's container profile under our name, denying writes to sysfs uevent files.
    WayDroid-ATV's ueventd (16, 17) mounts its own read-write sysfs and writes "add" into every
    device's uevent file at boot: the kernel replays those events on the host, where the desktop
    re-adds its GPUs and input devices (GNOME can crash on it). Android needs only the nodes the
    container config binds, and apexd's other sysfs writes stay allowed."""
    head = "profile {} ".format(stock_name)
    if head not in text:
        raise RuntimeError("unexpected AppArmor profile " + stock_name)
    text = text.replace(head, "profile {} ".format(APPARMOR_PROFILE), 1).replace(stock_name + "//", APPARMOR_PROFILE + "//")
    return text.replace("{\n", "{\n  deny /**/uevent w,\n", 1)


def load_apparmor_profile():
    """Our profile's name once loaded; None without AppArmor or stock Waydroid's profile."""
    name = stock.tools().helpers.lxc.LXC_APPARMOR_PROFILE
    if not apparmor_profile_loaded(name):
        return None
    with open(os.path.join("/etc/apparmor.d/lxc", name)) as f:
        text = apparmor_profile(f.read(), name)
    try:
        with open(APPARMOR_FILE) as f:
            # loaded this boot (the file is on tmpfs) and unchanged: skip the parser, slow under _pin_lock
            if f.read() == text and apparmor_profile_loaded(APPARMOR_PROFILE):
                return APPARMOR_PROFILE
    except OSError:
        pass
    _write(APPARMOR_FILE, text)
    run(["apparmor_parser", "--replace", "--skip-cache", APPARMOR_FILE])
    return APPARMOR_PROFILE


LOOP_DEVICES = 256


def loop_entries():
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


VKMS_DEVICE = "/sys/kernel/config/vkms/waydroid-manager"
_vkms_lock = threading.Lock()   # starts run in parallel


def render_for(inst):
    """(gpu mode, Android's DRM node or None: stock Waydroid's pick) of this start; refuses what
    can't run. In software (vkms) and NVIDIA modes the node is our vkms device's; for a picked
    GPU, its render node."""
    key = android_of(inst)
    try:
        mode, node = gpu.mode(key, inst.get("gpu"))
    except ValueError as e:
        raise RuntimeError(str(e))
    if mode == "software" and key and catalog.get(key, "software", True) is False:
        raise RuntimeError("Android {} can't render in software: pick a GPU in Graphics".format(key))
    if mode == "nvidia":
        if not (key and catalog.get(key, "nvidia")):
            raise RuntimeError("Android {} has no NVIDIA build; pick another GPU in Graphics".format(key))
        if not nvidia.available():
            raise RuntimeError("NVIDIA rendering needs NVIDIA's proprietary driver")
    return mode, (vkms_card() if mode in ("vkms", "nvidia") else node)


def vkms_card():
    """Our vkms device's node, made on first use: Android renders on the CPU into its buffers,
    which minigbm can map for any use. Its one output is disconnected, so no desktop shows it,
    and our udev rule (loaded before it appears) tags it for GNOME to leave alone."""
    d = VKMS_DEVICE
    with _vkms_lock:
        try:
            enabled = _read(d + "/enabled").strip() == "1"
        except OSError:
            enabled = False
        if not enabled:
            # an older vkms ignores create_default_dev and makes its default device, whose
            # connected output the desktop would show
            if not gpu.vkms_supported():
                raise RuntimeError("rendering on NVIDIA or in software (Android 14, 17) needs Linux 6.19 or "
                                   "newer: older kernels' vkms can't make the hidden device Android draws into")
            if shutil.which("udevadm"):     # loads our rule; with no udev there's no desktop to hide from
                run(["udevadm", "control", "--reload"], check=False)
            run(["modprobe", "vkms", "create_default_dev=0"])
            # each step is skipped when done: this also completes a setup that failed partway
            for group in ("planes/plane", "crtcs/crtc", "encoders/encoder", "connectors/connector"):
                os.makedirs(os.path.join(d, group), exist_ok=True)
            for attr, value in (("planes/plane/type", "1"), ("connectors/connector/status", "2")):  # primary; disconnected
                with open(os.path.join(d, attr), "w") as f:
                    f.write(value)
            for target, link in (("crtcs/crtc", "planes/plane/possible_crtcs/crtc"),
                                 ("crtcs/crtc", "encoders/encoder/possible_crtcs/crtc"),
                                 ("encoders/encoder", "connectors/connector/possible_encoders/encoder")):
                if not os.path.lexists(os.path.join(d, link)):
                    os.symlink(os.path.join(d, target), os.path.join(d, link))
            with open(d + "/enabled", "w") as f:
                f.write("1")
    cards = glob.glob("/sys/devices/faux/waydroid-manager/drm/card*")
    if not cards:
        raise RuntimeError("software rendering needs the kernel's vkms module")
    node = "/dev/dri/" + os.path.basename(cards[0])
    # Android's apps open it with their own uids: the instance gets a node of its own, open to
    # all inside (private_nodes)
    return node


def ensure_videodev():
    """Android 17's ueventd aborts when /sys/class/video4linux is missing; loading videodev
    (no device needed) creates it."""
    if not os.path.isdir("/sys/class/video4linux"):
        run(["modprobe", "videodev"], check=False)
    if not os.path.isdir("/sys/class/video4linux"):
        raise RuntimeError("Android 17 needs the kernel's videodev module (/sys/class/video4linux)")


OVERCOMMIT = "/proc/sys/vm/overcommit_memory"


def ensure_overcommit():
    """Android's init.rc sets overcommit_memory to 1, but the container can't write /proc/sys and
    the setting is host-wide. Under the host's heuristic 0, Unreal Engine's 48 GB mmap at load
    fails and the game aborts. A strict 2 is the admin's choice and stays."""
    try:
        if _read(OVERCOMMIT).strip() == "0":
            with open(OVERCOMMIT, "w") as f:
                f.write("1")
            log.info("vm.overcommit_memory set to 1, as Android's init does")
    except OSError as e:
        log.warning("vm.overcommit_memory left as is: %s", e)


def sync_root(inst):
    """Root switch: Magisk in the instance's own lower layer (removed when off)."""
    if inst.getbool("root") and not android_of(inst):
        log.warning("%s: root needs an Android version Waydroid Manager knows; starting without it", inst.id)
    elif inst.getbool("root"):
        magisk.install(inst)
    elif os.path.isdir(os.path.join(inst.dir, "overlay", magisk.MAGISK.lstrip("/"))):
        magisk.remove(inst)


def fix_hwc(inst):
    """Backport startup fixes to known HWC binaries, for this mount only."""
    rel = "vendor/lib64/hw/hwcomposer.waydroid.so"
    try:
        fd = open_beneath(inst.rootfs, rel, os.O_RDONLY | os.O_NONBLOCK)
    except FileNotFoundError:
        return
    with os.fdopen(fd, "rb") as src:
        if not stat.S_ISREG(os.fstat(src.fileno()).st_mode):
            raise RuntimeError("hwcomposer is not a regular file")
        data = src.read(1 << 20)   # all known binaries are smaller; bound reads of guest files
        sha = hashlib.sha256(data).hexdigest()
        offset = HWC_THREADPOOL_CALLS.get(sha)
        if offset is None:
            return
        # NOP the call to configureRpcThreadpool(1, true) in hwc_binder_thread. The composer
        # service already configured four threads; shrinking its pool races startup and aborts.
        # https://github.com/WayDroid-ATV/android_hardware_waydroid/commit/bb49e333f3abb604f0eccba20168337117b754e8
        data = data[:offset] + b"\x90" * 5 + data[offset + 5:]
        if sha == HWC_NVIDIA_SHA:
            data = data[:0x61131] + HWC_NVIDIA_ROUNDTRIP + data[0x61131 + len(HWC_NVIDIA_ROUNDTRIP):]
        bind_patched(inst, src, data, "hwcomposer.waydroid.so", 0o644)
        log.info("%s: applied display startup fixes", inst.id)


def init_without_nnp(data):
    """init with its prctl(PR_SET_NO_NEW_PRIVS, 1) turned into prctl(0, 1), an EINVAL init does
    not check; None unless the call is there exactly once."""
    i = data.find(INIT_NNP)
    if i < 0 or data.find(INIT_NNP, i + 1) >= 0:
        return None
    return data[:i + 1] + b"\0" + data[i + 2:]


def fix_init(inst):
    """Waydroid's first-stage init on Android 16 and newer sets no_new_privs, which every app
    inherits; Android never does, and pairip-protected apps crash on purpose when they see it.
    Older images leave it to LXC (lxcconfig turns that off). For this mount only."""
    try:
        fd = open_beneath(inst.rootfs, "system/bin/init", os.O_RDONLY | os.O_NONBLOCK)
    except FileNotFoundError:
        return
    with os.fdopen(fd, "rb") as src:
        if not stat.S_ISREG(os.fstat(src.fileno()).st_mode):
            raise RuntimeError("init is not a regular file")
        data = init_without_nnp(src.read(16 << 20))   # known builds are ~3 MB; bound reads of guest files
        if data is None:
            return
        bind_patched(inst, src, data, "init", 0o755)
        log.info("%s: init no longer sets no_new_privs", inst.id)


def write_zygote_restart_rc(inst):
    """In the instance's own lower layer: unlike waydroid-init.rc's contents, it works on every image."""
    d = os.path.join(inst.dir, "overlay/system/etc/init")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "zygote_restart.rc"), "w") as f:
        f.write(ZYGOTE_RESTART_RC)


def fix_heap(inst):
    """waydroid-init sizes the Dalvik heap from sysinfo(), the host's RAM, not the container's limit:
    over 15 GB it picks 640m. ART's large object space reserves that much again in the low 4 GB,
    at a random spot that can fill the 1-2 GB range where Berberis maps translated code, and ARM
    games abort once that fills. Cap it at 512m, its pick for 3 to 15 GB, right after it runs.
    For this mount only."""
    # ponytail: 512m only makes that rarer (the space can still land in the range); the full fix is
    # -XX:LargeObjectSpace=map in dalvik.vm.extra-opts if it still happens (=disabled crashes zygote).
    try:
        fd = open_beneath(inst.rootfs, "vendor/etc/init/waydroid-init.rc", os.O_RDONLY | os.O_NONBLOCK)
    except FileNotFoundError:
        return
    with os.fdopen(fd, "rb") as src:
        if not stat.S_ISREG(os.fstat(src.fileno()).st_mode):
            raise RuntimeError("waydroid-init.rc is not a regular file")
        data = src.read(64 << 10)
        if data.count(WAYDROID_INIT_EXEC) != 1:
            return
        data = data.replace(WAYDROID_INIT_EXEC, WAYDROID_INIT_EXEC + b"    setprop dalvik.vm.heapsize 512m\n")
        bind_patched(inst, src, data, "waydroid-init.rc", 0o644)


def fix_angle(inst):
    """Unreal Engine games on an NVIDIA renderer use the ESSL 1 name of the video texture
    extension in ESSL 3 shaders; ANGLE rejects them and the game quits when a video starts.
    Patch known ANGLE builds to accept it, for this mount only."""
    try:
        fd = open_beneath(inst.rootfs, "system/lib64/libGLESv2_angle.so", os.O_RDONLY | os.O_NONBLOCK)
    except FileNotFoundError:
        return
    with os.fdopen(fd, "rb") as src:
        if not stat.S_ISREG(os.fstat(src.fileno()).st_mode):
            raise RuntimeError("libGLESv2_angle.so is not a regular file")
        data = bytearray(src.read(16 << 20))   # known builds are under 9 MB; bound reads of guest files
        edits = ANGLE_PATCHES.get(hashlib.sha256(data).hexdigest())
        if edits is None:
            return
        for offset, new in edits:
            new = bytes.fromhex(new)
            data[offset:offset + len(new)] = new
        bind_patched(inst, src, bytes(data), "libGLESv2_angle.so", 0o644)
        log.info("%s: ANGLE accepts Unreal Engine's video shaders", inst.id)


def fix_ndk_translation(inst):
    """Backport Android 17's non-fatal guest sp restoration in Berberis ExecuteGuestCall to
    known Android 11-16 libndk_translation.so builds, for this mount only."""
    try:
        fd = open_beneath(inst.rootfs, "system/lib64/libndk_translation.so", os.O_RDONLY | os.O_NONBLOCK)
    except FileNotFoundError:
        return
    with os.fdopen(fd, "rb") as src:
        if not stat.S_ISREG(os.fstat(src.fileno()).st_mode):
            raise RuntimeError("libndk_translation.so is not a regular file")
        data = bytearray(src.read(16 << 20))   # known builds are under 9 MB; bound reads of guest files
        patch = NDK_TRANSLATION_PATCHES.get(hashlib.sha256(data).hexdigest())
        if patch is None:
            return
        offset, new = patch
        new = bytes.fromhex(new)
        data[offset:offset + len(new)] = new
        bind_patched(inst, src, bytes(data), "libndk_translation.so", 0o644)
        log.info("%s: applied libndk_translation ExecuteGuestCall fix", inst.id)


ISA_PROP_CONTEXTS = (
    b"\nro.dalvik.vm.isa. u:object_r:dalvik_prop:s0\n"
    b"ro.dalvik.vm.isa.arm u:object_r:dalvik_prop:s0 exact string\n"
    b"ro.dalvik.vm.isa.arm64 u:object_r:dalvik_prop:s0 exact string\n"
)
PROP_AREAS = (
    "u:object_r:bootloader_prop:s0",
    "u:object_r:build_odm_prop:s0",
    "u:object_r:build_prop:s0",
    "u:object_r:build_vendor_prop:s0",
    "u:object_r:dalvik_config_prop:s0",
    "u:object_r:default_prop:s0",
    "u:object_r:exported_dalvik_prop:s0",
    "u:object_r:exported_default_prop:s0",
    "u:object_r:exported2_default_prop:s0",
    "u:object_r:qemu_hw_prop:s0",
    "u:object_r:vendor_default_prop:s0",
)


def fix_property_contexts(inst):
    """Put ro.dalvik.vm.isa.* in their own property file (dalvik_prop, unused elsewhere),
    so replacing that file after boot hides them from apps while system_server keeps its mapping."""
    if getattr(inst, "get", lambda _: "")("arm_translation") == "none":
        return
    rel = "system/etc/selinux/plat_property_contexts"
    try:
        fd = open_beneath(inst.rootfs, rel, os.O_RDONLY | os.O_NONBLOCK)
    except FileNotFoundError:
        return
    with os.fdopen(fd, "rb") as src:
        if not stat.S_ISREG(os.fstat(src.fileno()).st_mode):
            raise RuntimeError("plat_property_contexts is not a regular file")
        data = src.read((1 << 20) + 1)
        if len(data) > 1 << 20:
            raise ValueError("plat_property_contexts is too large")
        if b"ro.dalvik.vm.isa.arm " in data:
            return
        bind_patched(inst, src, data + ISA_PROP_CONTEXTS, "plat_property_contexts", 0o644)


def fix_cpuinfo(inst):
    """Bind the fake ARM64 cpuinfo over any static cpuinfo templates in /system/etc."""
    for name, features in HOUDINI_FEATURES.items():
        data = cpuinfo_text(cpu_count(inst), features).encode()
        try:
            fd = open_beneath(inst.rootfs, "system/etc/" + name, os.O_RDONLY | os.O_NONBLOCK)
        except FileNotFoundError:
            continue
        with os.fdopen(fd, "rb") as src:
            if stat.S_ISREG(os.fstat(src.fileno()).st_mode):
                bind_patched(inst, src, data, name, 0o644)


def patch_prop_area(data, updates):
    """Update short (< 92 byte) properties in a Bionic prop_area image; returns the new bytes,
    or None if none of updates were found."""
    if len(data) < 128:
        return None
    buf = bytearray(data)
    changed = False
    for key, val in updates.items():
        val_b = val.encode()
        if len(val_b) >= 92:
            raise ValueError("property value too long: " + key)
        needle = key.encode() + b"\0"
        i = 128 + 96
        while True:
            idx = buf.find(needle, i)
            if idx < 0:
                break
            i = idx + 1
            # In prop_info, name immediately follows the 4-byte serial and 92-byte NUL-padded value
            if buf[idx - 1] != 0:
                continue
            serial = struct.unpack_from("<I", buf, idx - 96)[0]
            old_len = serial >> 24
            if old_len >= 92 or buf[idx - 92:idx].find(b"\0") != old_len:
                continue
            new_serial = (len(val_b) << 24) | ((serial + 2) & 0x00ffffff)
            struct.pack_into("<I92s", buf, idx - 96, new_serial, val_b)
            changed = True
    if not changed:
        return None
    area_serial = struct.unpack_from("<I", buf, 4)[0]
    struct.pack_into("<I", buf, 4, (area_serial + 2) & 0xffffffff)
    return bytes(buf)


def _replace_prop_area(dir_fd, name, updates):
    """Replace a prop_area file with a new inode so processes that already mapped the old one
    (system_server) keep the original values while newly opened mappings (apps) see updates."""
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    except FileNotFoundError:
        return
    selinux = None
    with os.fdopen(fd, "rb") as src:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return
        try:
            selinux = os.getxattr(fd, "security.selinux")
        except OSError:
            pass
        patched = patch_prop_area(src.read(256 << 10), updates)
    if patched is None:
        return
    tmp = name + ".tmp"
    try:
        os.unlink(tmp, dir_fd=dir_fd)
    except FileNotFoundError:
        pass
    tfd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o444, dir_fd=dir_fd)
    try:
        with os.fdopen(tfd, "wb") as out:
            out.write(patched)
            os.fchmod(out.fileno(), st.st_mode & 0o777)
            if selinux is not None:
                try:
                    os.setxattr(out.fileno(), "security.selinux", selinux)
                except OSError:
                    pass
        os.replace(tmp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    except BaseException:
        try:
            os.unlink(tmp, dir_fd=dir_fd)
        except OSError:
            pass
        raise


def hide_emulator_props(inst):
    """Once Android has booted (zygote initialized the native bridge and system_server cached
    SUPPORTED_ABIS and mapped dalvik_prop), scrub the emulator-identifying properties in
    /dev/__properties__ so apps see an ARM64 device with no native bridge."""
    pid = container_pid(inst.id)
    if not pid:
        return
    dev_props = devices.props_for(inst.get("device_model"), inst.cfg["properties"])
    # zygote's Build.TYPE and system_server's VINTF check already saw the image's own (devices.build_props)
    updates = {"ro.dalvik.vm.native.bridge": "0", "qemu.hw.mainkeys": "", "ro.build.type": "user"}
    for k in ("ro.build.product", "ro.product.board", "ro.hardware", "ro.bootloader", "ro.build.tags"):
        if k in dev_props:
            updates[k] = dev_props[k]
    if "ro.hardware" in dev_props:
        updates["ro.boot.hardware"] = dev_props["ro.hardware"]
    if "ro.build.product" in dev_props:
        dev = dev_props["ro.build.product"]
        updates["ro.build.flavor"] = dev + "-user"
        updates["ro.lineage.device"] = dev
        updates["ro.board.platform"] = dev
    for f in devices.FIELDS:
        v = dev_props.get("ro.product.waydroid." + f)
        if v:
            updates["ro.product." + f] = v
            for part in ("system", "vendor", "odm", "product", "system_ext", "bootimage", "vendor_dlkm", "odm_dlkm"):
                updates["ro.product.{}.{}".format(part, f)] = v
    if inst.get("arm_translation") != "none":
        updates["ro.product.cpu.abi"] = "arm64-v8a"
        updates["ro.arch"] = "arm64"
        updates["ro.berberis.version"] = ""
        updates["ro.ndk_translation.version"] = ""
        for pfx in ("ro.", "ro.system.", "ro.vendor.", "ro.odm.", "ro.product.", "ro.system_ext."):
            updates[pfx + "product.cpu.abilist"] = "arm64-v8a,armeabi-v7a,armeabi"
            updates[pfx + "product.cpu.abilist32"] = "armeabi-v7a,armeabi"
            updates[pfx + "product.cpu.abilist64"] = "arm64-v8a"
    try:
        dir_fd = open_in_container(pid, "dev/__properties__", os.O_RDONLY | os.O_DIRECTORY)
    except OSError:
        return
    try:
        for name in PROP_AREAS:
            try:
                fd = os.open(name, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
            except FileNotFoundError:
                continue
            with os.fdopen(fd, "r+b") as f:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                    continue
                patched = patch_prop_area(f.read(256 << 10), updates)
                if patched is not None:
                    f.seek(0)
                    f.write(patched)
        if inst.get("arm_translation") != "none":
            _replace_prop_area(dir_fd, "u:object_r:dalvik_prop:s0",
                               {"ro.dalvik.vm.isa.arm": "", "ro.dalvik.vm.isa.arm64": ""})
    finally:
        os.close(dir_fd)


def finish_boot(inst):
    try:
        # LXC's proc:mixed bind-mounts /proc/sys after lxc.mount.entry, covering proc/sys/dev;
        # mounting it here propagates via shared /proc/sys to zygote and all apps.
        attach(inst.id, ["/system/bin/mount", "-t", "tmpfs", "-o", "nosuid,nodev,noexec,size=4k,mode=755",
                         "tmpfs", "/proc/sys/dev"], check=False)
        if wait_boot(inst):
            hide_emulator_props(inst)
    except Exception:  # noqa: BLE001
        log.exception("%s: post-boot property scrub failed", inst.id)


def bind_patched(inst, src, data, name, mode):
    """Mount a copy of the guest file open as src, with data, over it."""
    copy = os.path.join(inst.dir, name)
    with open(copy + ".tmp", "wb") as patched:
        patched.write(data)
        patched.flush()
        os.fchmod(patched.fileno(), mode)
        os.replace(copy + ".tmp", copy)
        # Mount through the checked fds: writable guest overlays may contain hostile links.
        # Keep the copy linked: Android's HAL loader requires realpath() to resolve it.
        bind_mount("/proc/self/fd/{}".format(patched.fileno()), "/proc/self/fd/{}".format(src.fileno()))


def write_hosts(inst, ip):
    """Resolve the UTS hostname locally: Unity games can look it up on their main thread."""
    fd = open_beneath(inst.rootfs, "system/etc/hosts", os.O_RDONLY | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as src:
        if not stat.S_ISREG(os.fstat(src.fileno()).st_mode):
            raise ValueError("hosts is not a regular file")
        data = src.read((16 << 20) + 1)
        if len(data) > 16 << 20:
            raise ValueError("hosts file is too large")
        entry = "{} waydroid-{}\n".format(ip, inst.id.replace("_", "-")).encode()
        bind_patched(inst, src, entry + data, "hosts", 0o644)


def mount_rootfs(inst, images_dir, gpu_layers=()):
    """system.img + overlays, vendor.img + overlays, like stock mount_rootfs. Below the instance's
    own layer come the shared ones: GPU (NVIDIA's guest build), ARM translation, Google Play,
    the 64-bit WebView, and stock Waydroid's overlay when the image is stock's Android version
    (it was made for that). Each layer's system/ and vendor/ join the matching stack. Returns the ARM
    translation layer it mounted, or None."""
    rootfs = inst.rootfs
    sync_root(inst)
    write_zygote_restart_rc(inst)
    umount_tree(rootfs)
    mount_image(os.path.join(images_dir, "system.img"), rootfs)
    sdk = stock.read_prop_file(rootfs + "/system/build.prop", "ro.build.version.sdk")
    arm = armtrans.layer(inst.get("arm_translation"), sdk)
    wv = (webview.layer(rootfs, os.path.join(images_dir, webview.LAYER))
          if catalog.get(android_of(inst), "webview64") else None)
    shared = list(gpu_layers) + [d for d in (arm, images.gapps_layer(inst.image_id), wv) if d]
    if os.path.isdir(paths.STOCK_OVERLAY) and runs_stock_android(inst):
        shared.append(paths.STOCK_OVERLAY)
    lowers = [os.path.join(inst.dir, "overlay")] + [d for d in shared if d == paths.STOCK_OVERLAY or
                                                    os.path.isdir(os.path.join(d, "system"))]
    mount_overlay(lowers + [rootfs], rootfs, os.path.join(inst.dir, "overlay_rw/system"),
                  os.path.join(inst.dir, "overlay_work/system"),
                  writable=inst.getbool("system_writable"))
    # rootfs/vendor comes from the system overlay, whose upper layer Android writes
    mount_image(os.path.join(images_dir, "vendor.img"), beneath(rootfs, "vendor"))
    vlowers = [d + "/vendor" for d in [os.path.join(inst.dir, "overlay")] + shared if os.path.isdir(d + "/vendor")]
    mount_overlay(vlowers + [rootfs + "/vendor"], rootfs + "/vendor",
                  os.path.join(inst.dir, "overlay_rw/vendor"), os.path.join(inst.dir, "overlay_work/vendor"),
                  writable=inst.getbool("system_writable"))
    fix_hwc(inst)
    fix_init(inst)
    fix_heap(inst)
    fix_ndk_translation(inst)
    fix_property_contexts(inst)
    fix_cpuinfo(inst)
    if gpu_layers:
        fix_angle(inst)
    for egl_path in ("/vendor/lib/egl", "/vendor/lib64/egl"):
        if os.path.isdir(egl_path):
            bind(egl_path, beneath(rootfs, egl_path))
    if is_mount("/odm"):
        bind("/odm", beneath(rootfs, "odm_extra"))
    elif os.path.isdir("/vendor/odm"):
        bind("/vendor/odm", beneath(rootfs, "odm_extra"))
    return arm


def detect_protocols(inst):
    sdk = stock.read_prop_file(inst.rootfs + "/system/build.prop", "ro.build.version.sdk")
    try:
        sdk = int(sdk)
    except ValueError:
        log.error("%s: could not read Android SDK level from system.img", inst.id)
        sdk = 0
    rpc, sm = stock.protocols_for_sdk(sdk, stock.known_sm_protocols())
    w = inst.cfg["waydroid"]
    if w.get("binder_protocol") != rpc or w.get("service_manager_protocol") != sm:
        w["binder_protocol"] = rpc
        w["service_manager_protocol"] = sm
        inst.save()


def one_per_key(lines):
    """One line per property, the last value winning in the first one's place: Android 13
    takes a repeated key's last line, 14 and newer its first."""
    out = {}
    for line in lines:
        if line.strip():
            out[line.partition("=")[0]] = line
    return list(out.values())


def host_timezone():
    try:
        return os.readlink("/etc/localtime").partition("zoneinfo/")[2]
    except OSError:
        return ""


SIZE_PROPS = ("persist.waydroid.width", "persist.waydroid.height")


def matches_display(inst):
    """A 0 width or height: Android's display takes its window's monitor's size, and follows it
    (session/wlproxy.py follow_display). No prop may pin it then, stock's or the device's own."""
    return inst.get("width") == "0" or inst.get("height") == "0"


def stock_props(inst, arm, mode):
    """Stock Waydroid's [properties] a start keeps, over our defaults (arm, mode: see write_props)."""
    kind = inst.get("arm_translation")
    stock_way = runs_stock_android(inst)
    # Clicks reach apps as touches, as on a phone: touch-only apps (most games) ignore mouse input
    out = {"persist.waydroid.fake_touch": "*"}
    for k, v in stock.load_stock_cfg()["properties"].items():
        # stock's graphics choice holds while #0 renders as stock does; elsewhere ours follow
        # the Graphics setting
        if k in GRAPHICS_PROPS and not (inst.index == 0 and graphics_key(inst, mode) == "gpu auto"):
            continue
        # its ARM translation (waydroid_script's) is in its overlay, made for stock's Android
        if k in armtrans.ALL_PROPS and (arm or kind == "none" or not stock_way):
            continue
        if k in SIZE_PROPS and matches_display(inst):
            continue
        out[k] = v
    return out


def identity_props(inst):
    """The device model's props, and the production build's over the image's own (devices.build_props)
    minus what the instance sets itself."""
    dev_props = devices.props_for(inst.get("device_model"), inst.cfg["properties"])
    # Android 16's Lineage props are in the product partition's build.prop, 11 to 15's in system's
    image = {k: stock.read_prop_file(inst.rootfs + "/system/build.prop", k)
             or stock.read_prop_file(inst.rootfs + "/system/product/etc/build.prop", k)
             for k in devices.IMAGE_PROPS}
    build = devices.build_props(dev_props, image)
    return dev_props, {k: v for k, v in build.items() if k not in inst.cfg["properties"]}


def write_props(inst, session, arm, render=("gpu", None)):
    """Generate waydroid_base.prop and waydroid.prop for this start. arm: the mounted ARM
    translation layer (None: off, or none of ours: then stock's own stays on stock's Android,
    the image's own elsewhere). render: see render_for."""
    # Effective config: stock [properties], then ours (the image's needs), then the instance's own
    eff = configparser.ConfigParser(interpolation=None)
    eff.read_dict(inst.cfg)
    mode, node = render
    kind = inst.get("arm_translation")
    eff["properties"] = stock_props(inst, arm, mode)
    if arm:
        eff["properties"].update(armtrans.PROPS[kind])
    elif kind == "none":
        eff["properties"]["ro.dalvik.vm.native.bridge"] = "0"   # also switches off the image's own
    dev_props, build = identity_props(inst)
    key = android_of(inst)
    if key:
        eff["properties"].update(catalog.get(key, "props", {}))
    if catalog.get(key, "webview64") and os.path.isdir(os.path.join(images.image_dir(inst.image_id), webview.LAYER)):
        # Android keeps a package's ABI until the build fingerprints change: this one (there's no
        # oem partition) makes a device made before the 64-bit WebView re-derive it, once. It
        # repeats the build's own fingerprint, like the other partitions' do, plus the layer
        # revision so an updated APK is rescanned too.
        fp = (inst.cfg["properties"].get("ro.build.fingerprint") or build.get("ro.build.fingerprint")
              or stock.read_prop_file(inst.rootfs + "/system/build.prop", "ro.build.fingerprint"))
        eff["properties"]["ro.oem.build.fingerprint"] = (fp or "waydroid-manager") + ":" + webview.LAYER
    if mode == "gpu" and node:
        eff["waydroid"]["drm_device"] = node        # stock's props follow the picked GPU
    if mode == "vkms":
        eff["properties"].update(gpu.VKMS_PROPS)
        eff["properties"].update(catalog.get(key, "software_props", {}))
    elif mode == "software":
        eff["properties"].update(gpu.SOFTWARE_PROPS)
    elif mode == "gpu" and gpu.nvidia_display():
        # The desktop can't import this GPU's buffers, so the window proxy shows linear ones as
        # shared memory: minigbm_gbm_mesa allocates linear when NVIDIA's layouts are all the
        # desktop offers besides it (the hwcomposer publishes them as waydroid.modifiers.*)
        eff["properties"].update(gpu.OTHER_GPU_PROPS)
    elif mode == "nvidia":
        eff["properties"].update(gpu.NVIDIA_PROPS)
        eff["properties"]["ro.hardware.gralloc"] = nvidia.GRALLOC[catalog.get(key, "nvidia")]
        eff["properties"].update(catalog.get(key, "nvidia_props", {}))
    if node:
        eff["properties"]["gralloc.gbm.device"] = node
    if os.path.exists(wallpaper_path(inst)):
        # Android's default wallpaper, shown until the user picks one of their own in Android
        eff["properties"]["ro.config.wallpaper"] = "/" + WALLPAPER_IN_ANDROID
    for k, v in inst.cfg["properties"].items():
        if inst.owner_uid != 0 and PROTECTED_PROP_RE.match(k):
            log.warning("%s: ignoring property %s (only root may set it)", inst.id, k)
            continue
        if k in SIZE_PROPS and matches_display(inst):
            continue
        eff["properties"][k] = v
    eff_path = os.path.join(inst.dir, "effective.cfg")
    with open(eff_path, "w") as f:
        eff.write(f)
    a = stock_args(inst, eff_path)
    t = stock.tools()
    t.helpers.lxc.make_base_props(a)
    base = os.path.join(inst.dir, "waydroid_base.prop")
    with open(base) as f:
        # split("\n"), not splitlines(): see instance.validate_prop
        props = [p for p in f.read().split("\n")
                 if p and not p.startswith(("waydroid.system_ota=", "waydroid.vendor_ota=", "waydroid.updater.disabled="))]
    props.append("waydroid.updater.disabled=true")
    _write(base, "\n".join(one_per_key(props)) + "\n")

    full = os.path.join(inst.dir, "waydroid.prop")
    t.helpers.images.make_prop(a, session, full)
    extra = ["waydroid.manager.instance=" + inst.id]
    # Device model: ro.product.waydroid.* win in Android's product property source order
    for k, v in list(dev_props.items()) + list(build.items()):
        extra.append("{}={}".format(k, v))
    if not matches_display(inst):
        extra += ["persist.waydroid.width=" + inst.get("width"), "persist.waydroid.height=" + inst.get("height")]
    if host_timezone():
        extra.append("persist.sys.timezone=" + host_timezone())
    with open(full) as f:
        lines = [p for p in f.read().split("\n") if p]
    _write(full, "\n".join(one_per_key(lines + extra)) + "\n")
    bind_file(full, beneath(inst.rootfs, "vendor/waydroid.prop", create_dir=False))


# The renderers #0 shares with stock Waydroid's own rendering (its pick of GPU, or software)
STOCK_GRAPHICS = ("gpu auto", "software")


def graphics_key(inst, mode):
    """Which renderer the apps' shader caches of this start come from."""
    return "gpu " + inst.get("gpu") if mode == "gpu" else mode


def start(inst, net, hosts, session_in, uid, in_use, cpus_busy=list):
    """Bring the container up. session_in: validated dict from the session process.
    in_use: see images.gc. cpus_busy(): the other running or starting instances' (cpus limit,
    pinned CPUs)."""
    pw = pwd.getpwuid(uid)
    if not os.path.exists("/sys/fs/cgroup/cgroup.controllers"):
        raise RuntimeError(paths.CGROUP_V2_NEEDED)
    if inst.index == 0:
        _stock_stopped()
    images_dir = select_image(inst, in_use)
    if inst.index != 0 and catalog.get(inst.get("android"), "videodev"):
        ensure_videodev()
    if inst.index == 0 and inst.image_id != images.stock_image_id():
        # stock's data must never boot an older Android than stock's own
        raise RuntimeError("stock Waydroid's images are changing; try again in a minute")
    if inst.cfg["instance"].pop("wipe_overlay_rw", None) == "true":
        # system_writable was turned off: what Android wrote to /system and /vendor meanwhile
        # (a su binary, init scripts) must not stay on as the top read-only layer
        log.info("%s: system partition no longer writable, dropping its changes", inst.id)
        wipe_overlay_rw(inst)
        inst.save()
    ensure_dirs(inst)
    a = stock_args(inst)
    binder.ensure_binderfs(a)
    binder.ensure_nodes(a, inst.index)
    render = render_for(inst)
    with _pin_lock:
        write_lxc_config(inst, net, cpus_busy(), render)
    try:
        net.ensure_up(hosts)
        set_device_permissions()
        ensure_overcommit()

        # Sockets: validate the caller's and bind them at root-owned paths
        stage = paths.staging_dir(inst.id)
        umount_tree(stage)
        os.makedirs(stage, mode=0o755, exist_ok=True)
        wl = os.path.join(stage, "wayland-0")
        stage_socket(session_in["wayland_socket"], wl, uid)
        pulse = ""
        if session_in.get("pulse_socket"):
            try:
                pulse = os.path.join(stage, "pulse-native")
                stage_socket(session_in["pulse_socket"], pulse, uid)
            except (OSError, PermissionError) as e:
                log.warning("%s: no audio: %s", inst.id, e)
                pulse = ""
        venus = ""
        if render[0] == "nvidia":
            venus = os.path.join(stage, "venus")
            stage_dir(session_in.get("venus_dir", ""), venus, uid)
        _write(os.path.join(inst.lxc_dir, "config_session"),
               lxcconfig.session_entries(wl, pulse, inst.data_dir, venus))

        if inst.index == 0:
            mount_stock_data(inst)
        else:
            guard_data(inst)
        # Shader caches of another renderer crash Android 13's apps (storage.clear_shader_caches).
        # #0's data is also stock Waydroid's: unless it renders as stock does, they go each time
        key = graphics_key(inst, render[0])
        if inst.cfg["instance"].get("shader_caches") != key or inst.index == 0 and key not in STOCK_GRAPHICS:
            storage.clear_shader_caches(inst.data_dir)
            inst.cfg["instance"]["shader_caches"] = key
            inst.save()
        guest = nvidia.guest_layers(catalog.get(android_of(inst), "nvidia")) if render[0] == "nvidia" else []
        arm = mount_rootfs(inst, images_dir, guest)
        write_hosts(inst, net.ip_for(inst))
        detect_protocols(inst)
        session = {
            "user_name": pw.pw_name, "user_id": str(uid), "group_id": str(pw.pw_gid),
            "waydroid_data": inst.data_dir,
            "background_start": "true" if session_in.get("background_start") == "true" else "false",
            "lcd_density": inst.get("dpi"),
        }
        write_props(inst, session, arm, render)
        r = run(["lxc-start", "-P", paths.LXC_PATH, "-n", inst.container, "-d",
                 "-o", os.path.join(inst.dir, "container.log"), "-l", "NOTICE", "--", "/init"], check=False)
        if r.returncode != 0:
            raise CommandError("lxc-start failed: " + (r.stderr or r.stdout).strip()[-500:])
        run(["lxc-wait", "-P", paths.LXC_PATH, "-n", inst.container, "-s", "RUNNING", "-t", "15"], check=False)
        if lxc_state(inst.id) != "RUNNING":
            raise RuntimeError("container failed to start; see {}".format(os.path.join(inst.dir, "container.log")))
        net.isolate(inst.veth)
        threading.Thread(target=finish_boot, args=(inst,), daemon=True, name="boot-" + inst.id).start()
    except Exception:
        cleanup(inst)
        raise


def stop(inst, keep_stock=False):
    if inst.index == 0 and lxc_state(inst.id) in ("RUNNING", "FROZEN"):
        # stock Waydroid's window doesn't turn with Android: pin its display again (watch_rotation)
        try:
            unfreeze(inst)   # the restore command must finish before frozen #0 is killed too
            attach(inst.id, ["/system/bin/sh", "-c", "wm fixed-to-user-rotation default 2>/dev/null || "
                             "wm set-fix-to-user-rotation enabled"], check=False, timeout=10,
                   env={"PATH": "/system/bin:/system/xbin:/vendor/bin"})
        except CommandError as e:
            log.warning("%s: rotation not pinned for stock Waydroid: %s", inst.id, e)
    if lxc_state(inst.id) != "STOPPED":
        run(["lxc-stop", "-P", paths.LXC_PATH, "-n", inst.container, "-k"], check=False)
        run(["lxc-wait", "-P", paths.LXC_PATH, "-n", inst.container, "-s", "STOPPED", "-t", "15"], check=False)
    cleanup(inst, keep_stock)


def cleanup(inst, keep_stock=False):
    """Unmount everything belonging to a stopped instance. #0 gives stock Waydroid its data
    back, unless keep_stock (a reboot) or its container is somehow still up."""
    umount_tree(inst.rootfs)
    umount_tree(paths.staging_dir(inst.id))
    if inst.index == 0:
        if lxc_state(inst.id) != "STOPPED":
            log.error("%s: the container didn't stop; stock Waydroid stays paused", inst.id)
            return
        if inst.cfg["instance"].get("shader_caches") not in STOCK_GRAPHICS and os.path.ismount(inst.data_dir):
            storage.clear_shader_caches(inst.data_dir)      # stock Waydroid starts on its own
        umount_tree(inst.data_dir)
        if not keep_stock:
            release_stock()


def freeze(inst):
    if lxc_state(inst.id) == "RUNNING":
        run(["lxc-freeze", "-P", paths.LXC_PATH, "-n", inst.container])
        run(["lxc-wait", "-P", paths.LXC_PATH, "-n", inst.container, "-s", "FROZEN", "-t", "10"], check=False)


def unfreeze(inst):
    if lxc_state(inst.id) == "FROZEN":
        run(["lxc-unfreeze", "-P", paths.LXC_PATH, "-n", inst.container])
        run(["lxc-wait", "-P", paths.LXC_PATH, "-n", inst.container, "-s", "RUNNING", "-t", "10"], check=False)


def wait_boot(inst, timeout=180):
    """Poll sys.boot_completed via lxc-attach (root, no binder)."""
    deadline = time.time() + timeout
    env = {"PATH": "/system/bin:/system/xbin:/vendor/bin", "ANDROID_ROOT": "/system", "ANDROID_DATA": "/data"}
    while time.time() < deadline:
        if lxc_state(inst.id) not in ("RUNNING",):
            return False
        r = attach(inst.id, ["/system/bin/getprop", "sys.boot_completed"], check=False, env=env)
        if r.stdout.strip() == "1":
            return True
        time.sleep(2)
    return False


# Waydroid pins the display to the user rotation (no sensors), so apps wanting the other orientation
# are letterboxed. In the full-UI window (active_apps "Waydroid") let it follow them, like a phone;
# an app's own window (single- or multi-window mode) doesn't turn, so there it stays pinned. Checks
# every half second and prints the rotation (Surface.ROTATION_*) when it changes: lines every half
# second woke the daemon, session and proxy for nothing. And every 10 s regardless: writing is how
# a loop whose reader died (a daemon restart; KillMode=process leaves lxc-attach) gets SIGPIPE and
# ends. Android 11 names the setting set-fix-to-user-rotation and has no "default" (its own is
# "enabled").
ROTATION_LOOP = """
last= shown= n=0
while :; do
  m=default old=enabled
  [ "$(getprop waydroid.active_apps)" = Waydroid ] && [ "$(getprop persist.waydroid.multi_windows)" != true ] \\
    && m=disabled old=disabled
  r=$(dumpsys window displays 2>/dev/null | grep -m1 -o 'mRotation=[0-3]')
  if [ -n "$r" ] && [ "$m" != "$last" ]; then
    wm fixed-to-user-rotation $m >/dev/null 2>&1 || wm set-fix-to-user-rotation $old >/dev/null 2>&1
    wm set-ignore-orientation-request false >/dev/null 2>&1
    last=$m
  fi
  n=$((n + 1))
  if [ -n "$r" ] && { [ "$r" != "$shown" ] || [ $n -ge 20 ]; }; then
    echo "${r#mRotation=}"
    shown=$r n=0
  fi
  sleep 0.5
done
"""


def watch_rotation(inst, fd):
    """Write Android's display rotation to fd (the session's pipe to its proxy) when it changes,
    for as long as the pipe has a reader: across Android reboots too. Runs in a thread."""
    os.set_blocking(fd, False)          # a reader that falls behind loses lines, never blocks us
    gone = select.poll()
    gone.register(fd, select.POLLERR)   # a pipe whose reader closed
    cmd = ["lxc-attach", "-P", paths.LXC_PATH, "-n", inst.container, "--clear-env",
           "--set-var", "PATH=/system/bin:/system/xbin:/vendor/bin", "--", "/system/bin/sh", "-c", ROTATION_LOOP]
    try:
        while not gone.poll(0):
            if lxc_state(inst.id) in ("RUNNING", "FROZEN"):
                # its own pipe: lxc-attach chowns/chmods its stdio, never the caller's fd
                p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL)
                try:
                    # lines come only on a change, none while frozen: wake for a reader gone too
                    ev = select.poll()
                    ev.register(fd, select.POLLERR)
                    ev.register(p.stdout, select.POLLIN)
                    while True:
                        if fd in dict(ev.poll()):
                            return          # the reader is gone
                        data = os.read(p.stdout.fileno(), 4096)
                        if not data:
                            break           # Android stopped or rebooted
                        try:
                            os.write(fd, data)
                        except BlockingIOError:
                            pass
                except OSError:             # EPIPE: the proxy is gone
                    return
                finally:
                    p.kill()
                    p.wait()
                    p.stdout.close()
            time.sleep(2)
    finally:
        os.close(fd)


def load(iid):
    return Instance.load(iid)
