# SPDX-License-Identifier: GPL-3.0-or-later
"""A device's directory, the image set it runs, and its root filesystem.

The root is the image's system and vendor, each an overlay: the device's own layer on top, then
the shared ones (GPU, ARM translation, Google Play, the 64-bit WebView, stock's overlay), then the
image. Android writes to the device's own upper layer only, and only with system_writable.
"""
import os
import pwd
import shutil
from typing import Optional

from .. import catalog, paths, stock
from ..instance import Instance
from . import armtrans, images, magisk, sharing, webview
from .fixes import (fix_angle, fix_cpuinfo, fix_heap, fix_hwc, fix_init, fix_ndk_translation, fix_property_contexts,
                    write_sound_rc, write_zygote_restart_rc)
from .util import (beneath, bind, chown_tree_top, guard_mount, is_mount, log, mount_image, mount_overlay,
                   open_file_beneath, umount_tree)

DATA_MODE = 0o771           # Android's own for /data


def ensure_dirs(inst: Instance, own_data: bool = True) -> None:
    """own_data False: a new data dir stays root's (0700) while the daemon fills it (a clone, an
    import), so its owner can't change it under the copy; the fill gives it to the owner."""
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
        if own_data:
            chown_tree_top(inst.data_dir, inst.owner_uid, pw.pw_gid, DATA_MODE)
        else:
            chown_tree_top(inst.data_dir, 0, 0, 0o700)


def give_data(inst: Instance) -> None:
    """A filled data dir to its owner (see ensure_dirs)."""
    pw = pwd.getpwuid(inst.owner_uid)
    os.chown(inst.data_dir, inst.owner_uid, pw.pw_gid, follow_symlinks=False)
    os.chmod(inst.data_dir, DATA_MODE)


def guard_data(inst: Instance) -> None:
    """nosuid,nodev on the host's view of the instance's data (see util.guard_mount). #0's is
    stock Waydroid's, mounted by mount_stock_data."""
    if inst.index != 0 and os.path.isdir(inst.data_dir):
        guard_mount(inst.data_dir)


def wipe_overlay_rw(inst: Instance) -> None:
    for d in ("overlay_rw", "overlay_work"):
        shutil.rmtree(os.path.join(inst.dir, d), ignore_errors=True)


def stock_android() -> Optional[str]:
    """The catalog version stock Waydroid's images are, or None (one Palemu doesn't
    offer, or not synced yet)."""
    sdk = images.read_cfg(images.current_id()).get("sdk", "")
    return catalog.key_for_sdk(int(sdk)) if sdk.isdigit() else None


def android_of(inst: Instance) -> Optional[str]:
    """The catalog version an instance runs: #0 runs stock's images."""
    return stock_android() if inst.index == 0 else inst.get("android")


def runs_stock_android(inst: Instance) -> bool:
    """Stock Waydroid's overlay, and what waydroid_script put there and in its properties (ARM
    translation), were made for stock's own Android version."""
    return android_of(inst) == stock_android()


def select_image(inst: Instance, in_use) -> str:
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
        raise RuntimeError("image set {} is missing; run 'palemu images update'".format(cur))
    return d


def sync_root(inst: Instance) -> None:
    """Root switch: Magisk in the instance's own lower layer (removed when off)."""
    if inst.getbool("root") and not android_of(inst):
        log.warning("%s: root needs an Android version Palemu knows; starting without it", inst.id)
    elif inst.getbool("root"):
        magisk.install(inst)
    elif os.path.isdir(os.path.join(inst.dir, "overlay", magisk.MAGISK.lstrip("/"))):
        magisk.remove(inst)


def mount_rootfs(inst: Instance, images_dir: str, gpu_layers=()) -> Optional[str]:
    """system.img + overlays, vendor.img + overlays, like stock mount_rootfs. Below the instance's
    own layer come the shared ones: GPU (NVIDIA's guest build), ARM translation, Google Play,
    the 64-bit WebView, and stock Waydroid's overlay when the image is stock's Android version
    (it was made for that). Each layer's system/ and vendor/ join the matching stack. Returns the ARM
    translation layer it mounted, or None."""
    rootfs = inst.rootfs
    sync_root(inst)
    write_zygote_restart_rc(inst)
    write_sound_rc(inst)
    umount_tree(rootfs)
    mount_image(os.path.join(images_dir, "system.img"), rootfs)
    sdk = stock.read_prop_file(rootfs + "/system/build.prop", "ro.build.version.sdk")
    sharing.overlay_sync(inst.dir, int(sdk) if sdk.isdigit() else 0)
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


PROP_FILE_MAX = 4 << 20


def rootfs_prop(inst: Instance, rel: str, key: str) -> str:
    """A property in a build.prop in the device's root, or "". With system_writable, Android can
    make that file a link to a host file, a FIFO or a device: it is opened beneath the root,
    only as a regular file, and read up to a size."""
    try:
        with open_file_beneath(inst.rootfs, rel) as f:
            data = f.read(PROP_FILE_MAX)
    except (OSError, ValueError):
        return ""
    return stock.prop_in(data.decode("utf-8", "replace").splitlines(), key)


def detect_protocols(inst: Instance) -> None:
    sdk = rootfs_prop(inst, "system/build.prop", "ro.build.version.sdk")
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
