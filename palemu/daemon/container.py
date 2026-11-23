# SPDX-License-Identifier: GPL-3.0-or-later
"""A device's container: starting, stopping, freezing, and the steps after boot.

Mirrors stock Waydroid's ``container_manager`` start and stop, with each device's own paths and
the jobs in the modules beside this one. Callers hold the device's lock.
"""
import os
import pwd
import threading
import time

from .. import catalog, lxcconfig, paths
from ..instance import Instance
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
from .util import CommandError, attach, log, lxc_state, run, stage_dir, stage_socket, umount_tree, write_atomic


def finish_setup(inst):
    """Images without a setup wizard of their own (MindTheGapps' is left out: it crashes):
    mark the device set up, or Google Play's check-in never happens."""
    for args in (("global", "device_provisioned", "1"), ("secure", "user_setup_complete", "1")):
        attach(inst.id, ["/system/bin/cmd", "settings", "put"] + list(args), check=False)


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


def start(inst, net, hosts, session_in, uid, in_use, cpus_busy=list):
    """Bring the container up. session_in: validated dict from the session process.
    in_use: see images.gc. cpus_busy(): the other running or starting instances' (cpus limit,
    pinned CPUs)."""
    pw = pwd.getpwuid(uid)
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
        write_atomic(os.path.join(inst.lxc_dir, "config_session"),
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


def load(iid):
    return Instance.load(iid)
