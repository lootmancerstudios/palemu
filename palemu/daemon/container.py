# SPDX-License-Identifier: GPL-3.0-or-later
"""A device's container: starting, stopping, freezing, and the steps after boot.

Mirrors stock Waydroid's ``container_manager`` start and stop, with each device's own paths. The
jobs a start is made of are in the modules beside this one: the root filesystem (rootfs), the LXC
configuration (lxcconf, hostdev, cpus), the property files (props), and the fixes to the image's
files (fixes). Callers hold the device's lock.
"""
import contextlib
import os
import pwd
import threading
import time
from typing import Callable

from .. import catalog, lxcconfig, paths
from ..files import write_atomic
from ..instance import ACTIVE, Instance
from .network import Network
from . import binder, images, nvidia, storage
from .cpus import pin_lock
from .fixes import write_hosts
from .graphics import STOCK_GRAPHICS, graphics_key, render_for
from .hostdev import ensure_overcommit, ensure_videodev, set_device_permissions
from .lxcconf import stock_args, write_lxc_config
from .propareas import hide_emulator_props
from .props import write_props
from .rootfs import android_of, detect_protocols, ensure_dirs, guard_data, mount_rootfs, select_image, wipe_overlay_rw
from .stockguard import ensure_stock_stopped, mount_stock_data, release_stock
from .util import CommandError, attach, log, lxc_state, run, stage_dir, stage_socket, umount_tree


LXC_WAIT_S = 15             # for the container to reach RUNNING or STOPPED
FREEZE_WAIT_S = 10
BOOT_TIMEOUT_S = 600     # Android drawing on the CPU in a small virtual machine can take several minutes
BOOT_POLL_S = 2
ANDROID_ENV = {"PATH": "/system/bin:/system/xbin:/vendor/bin"}


def lxc(cmd: str, inst: Instance, *args: str) -> list:
    return [cmd, "-P", paths.LXC_PATH, "-n", inst.container] + list(args)


# -- starting ---------------------------------------------------------------------------------

def start(inst: Instance, net: Network, hosts, session_in: dict, uid: int, in_use,
          cpus_busy: Callable[[], list] = list) -> None:
    """Bring the container up. session_in: validated dict from the session process.
    in_use: see images.gc. cpus_busy(): the other running or starting instances' (cpus limit,
    pinned CPUs)."""
    session = _session_props(inst, session_in, uid)     # an unknown uid fails here, before any change
    images_dir = _check_can_start(inst, in_use)
    ensure_dirs(inst)
    a = stock_args(inst)
    binder.ensure_binderfs(a)
    binder.ensure_nodes(a, inst.index)
    render = render_for(inst)
    with pin_lock:
        write_lxc_config(inst, net, cpus_busy(), render)
    try:
        net.ensure_up(hosts)
        set_device_permissions()
        ensure_overcommit()
        _stage_session(inst, session_in, uid, render[0])
        if inst.index == 0:
            mount_stock_data(inst)
        else:
            guard_data(inst)
        _match_shader_caches(inst, graphics_key(inst, render[0]))
        guest = nvidia.guest_layers(catalog.get(android_of(inst), "nvidia")) if render[0] == "nvidia" else []
        arm = mount_rootfs(inst, images_dir, guest)
        write_hosts(inst, net.ip_for(inst))
        detect_protocols(inst)
        write_props(inst, session, arm, render)
        _lxc_start(inst)
        net.isolate(inst.veth)
        follow_boot(inst)
    except Exception:
        cleanup(inst)
        raise


def _check_can_start(inst: Instance, in_use) -> str:
    """Refuse a start that can't work, and pick the image set: returns its directory."""
    if not os.path.exists("/sys/fs/cgroup/cgroup.controllers"):
        raise RuntimeError(paths.CGROUP_V2_NEEDED)
    if inst.index == 0:
        ensure_stock_stopped()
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
    return images_dir


def _stage_session(inst: Instance, session_in: dict, uid: int, mode: str) -> None:
    """The session's sockets, checked as the user's and bound at root-owned paths, which the
    container's config binds in: Wayland, PulseAudio if any, and Venus for NVIDIA."""
    stage = paths.staging_dir(inst.id)
    umount_tree(stage)
    private_stage(stage)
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
    if mode == "nvidia":
        venus = os.path.join(stage, "venus")
        stage_dir(session_in.get("venus_dir", ""), venus, uid)
    write_atomic(os.path.join(inst.lxc_dir, "config_session"),
                 lxcconfig.session_entries(wl, pulse, inst.data_dir, venus))
    write_atomic(boot_mark(inst), "")


def private_stage(stage: str) -> None:
    """The staging dir and the one above it, root's alone: the sockets bound there are the user's
    desktop and sound, which no other account may reach (LXC, as root, binds them in)."""
    os.makedirs(stage, mode=0o700, exist_ok=True)
    for d in (os.path.dirname(stage), stage):
        os.chown(d, 0, 0, follow_symlinks=False)
        os.chmod(d, 0o700)


def _match_shader_caches(inst: Instance, key: str) -> None:
    """Shader caches of another renderer crash Android 13's apps (storage.clear_shader_caches).
    #0's data is also stock Waydroid's: unless it renders as stock does, they go each time."""
    if inst.cfg["instance"].get("shader_caches") != key or inst.index == 0 and key not in STOCK_GRAPHICS:
        storage.clear_shader_caches(inst.data_dir)
        inst.cfg["instance"]["shader_caches"] = key
        inst.save()


def _session_props(inst: Instance, session_in: dict, uid: int) -> dict:
    """What stock's prop maker takes from a session: the user, the data and the density."""
    pw = pwd.getpwuid(uid)
    return {
        "user_name": pw.pw_name, "user_id": str(uid), "group_id": str(pw.pw_gid),
        "waydroid_data": inst.data_dir,
        "background_start": "true" if session_in.get("background_start") == "true" else "false",
        "lcd_density": inst.get("dpi"),
    }


def _lxc_start(inst: Instance) -> None:
    r = run(lxc("lxc-start", inst, "-d", "-o", os.path.join(inst.dir, "container.log"), "-l", "NOTICE",
                "--", "/init"), check=False)
    if r.returncode != 0:
        raise CommandError("lxc-start failed: " + (r.stderr or r.stdout).strip()[-500:])
    run(lxc("lxc-wait", inst, "-s", "RUNNING", "-t", str(LXC_WAIT_S)), check=False)
    if lxc_state(inst.id) != "RUNNING":
        raise RuntimeError("container failed to start; see {}".format(os.path.join(inst.dir, "container.log")))


# -- after boot -------------------------------------------------------------------------------

def boot_mark(inst: Instance) -> str:
    """A file there from a device's start until what follows its boot is done: a daemon restarted
    meanwhile (an update) then sees to it, and leaves a device that already had it alone."""
    return os.path.join(paths.staging_dir(inst.id), "booting")


def boot_pending(inst: Instance) -> bool:
    return os.path.exists(boot_mark(inst))


def follow_boot(inst: Instance) -> None:
    threading.Thread(target=finish_boot, args=(inst,), daemon=True, name="boot-" + inst.id).start()


def finish_boot(inst: Instance) -> None:
    """Runs in a thread once the container is up: what can only be done in a running Android."""
    try:
        # LXC's proc:mixed bind-mounts /proc/sys after lxc.mount.entry, covering proc/sys/dev;
        # mounting it here propagates via shared /proc/sys to zygote and all apps.
        attach(inst.id, ["/system/bin/mount", "-t", "tmpfs", "-o", "nosuid,nodev,noexec,size=4k,mode=755",
                         "tmpfs", "/proc/sys/dev"], check=False)
        if wait_boot(inst):
            hide_emulator_props(inst)
            if catalog.get(inst.get("android"), "adb_switch"):
                switch_adb_on(inst)
            with contextlib.suppress(OSError):
                os.unlink(boot_mark(inst))
    except Exception:  # noqa: BLE001
        log.exception("%s: post-boot property scrub failed", inst.id)


def switch_adb_on(inst: Instance) -> None:
    """USB debugging on, as the other images ship it: Android stops adbd without it once setup is
    done, and adb is how Palemu installs apps, reads the screen's elements and types for agents."""
    attach(inst.id, ["/system/bin/cmd", "settings", "put", "global", "adb_enabled", "1"], check=False)


def finish_setup(inst: Instance) -> None:
    """Images without a setup wizard of their own (MindTheGapps' is left out: it crashes):
    mark the device set up, or Google Play's check-in never happens."""
    for args in (("global", "device_provisioned", "1"), ("secure", "user_setup_complete", "1")):
        attach(inst.id, ["/system/bin/cmd", "settings", "put"] + list(args), check=False)


def wait_boot(inst: Instance, timeout: int = BOOT_TIMEOUT_S) -> bool:
    """Poll sys.boot_completed via lxc-attach (root, no binder)."""
    deadline = time.time() + timeout
    env = dict(ANDROID_ENV, ANDROID_ROOT="/system", ANDROID_DATA="/data")
    while time.time() < deadline:
        st = lxc_state(inst.id)
        if st == "FROZEN":          # paused while booting (its window closed): it boots on once thawed
            time.sleep(BOOT_POLL_S)
            deadline += BOOT_POLL_S
            continue
        if st != "RUNNING":
            return False
        r = attach(inst.id, ["/system/bin/getprop", "sys.boot_completed"], check=False, env=env)
        if r.stdout.strip() == "1":
            return True
        time.sleep(BOOT_POLL_S)
    # what waits for the boot (hiding the emulator's properties, a clone's new identity, marking
    # the device set up) is skipped this time: said, so a device that misses them can be told apart
    log.warning("%s: Android hadn't finished booting after %d s: what follows the boot is skipped "
                "until the next start", inst.id, timeout)
    return False


# -- stopping and freezing --------------------------------------------------------------------

def stop(inst: Instance, keep_stock: bool = False) -> None:
    if inst.index == 0 and lxc_state(inst.id) in ACTIVE:
        _repin_stock_rotation(inst)
    if lxc_state(inst.id) != "STOPPED":
        run(lxc("lxc-stop", inst, "-k"), check=False)
        run(lxc("lxc-wait", inst, "-s", "STOPPED", "-t", str(LXC_WAIT_S)), check=False)
    cleanup(inst, keep_stock)


def _repin_stock_rotation(inst: Instance) -> None:
    """Stock Waydroid's window doesn't turn with Android: pin its display again (rotation.py)."""
    try:
        unfreeze(inst)   # the restore command must finish before frozen #0 is killed too
        attach(inst.id, ["/system/bin/sh", "-c", "wm fixed-to-user-rotation default 2>/dev/null || "
                         "wm set-fix-to-user-rotation enabled"], check=False, timeout=10, env=dict(ANDROID_ENV))
    except CommandError as e:
        log.warning("%s: rotation not pinned for stock Waydroid: %s", inst.id, e)


def cleanup(inst: Instance, keep_stock: bool = False) -> None:
    """Unmount everything belonging to a stopped instance. #0 gives stock Waydroid its data
    back, unless keep_stock (a reboot) or its container is somehow still up."""
    umount_tree(inst.rootfs)
    umount_tree(paths.staging_dir(inst.id))
    if inst.index != 0:
        return
    if lxc_state(inst.id) != "STOPPED":
        log.error("%s: the container didn't stop; stock Waydroid stays paused", inst.id)
        return
    if inst.cfg["instance"].get("shader_caches") not in STOCK_GRAPHICS and os.path.ismount(inst.data_dir):
        storage.clear_shader_caches(inst.data_dir)      # stock Waydroid starts on its own
    umount_tree(inst.data_dir)
    if not keep_stock:
        release_stock()


def freeze(inst: Instance) -> None:
    if lxc_state(inst.id) == "RUNNING":
        run(lxc("lxc-freeze", inst))
        run(lxc("lxc-wait", inst, "-s", "FROZEN", "-t", str(FREEZE_WAIT_S)), check=False)


def unfreeze(inst: Instance) -> None:
    if lxc_state(inst.id) == "FROZEN":
        run(lxc("lxc-unfreeze", inst))
        run(lxc("lxc-wait", inst, "-s", "RUNNING", "-t", str(FREEZE_WAIT_S)), check=False)
