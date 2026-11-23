# SPDX-License-Identifier: GPL-3.0-or-later
"""After boot: Android's live property areas, rewritten so apps see an ARM phone.

The emulator's properties (the native bridge, x86 ABIs, Waydroid's names) are set while Android
boots, and the system needs them then. Once it has booted they are rewritten in place in
/dev/__properties__, where apps read them.
"""
import os
import stat
import struct
from typing import Optional

from .. import devices
from ..instance import Instance
from .util import container_pid, open_in_container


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


def patch_prop_area(data: bytes, updates: dict) -> Optional[bytes]:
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


def _replace_prop_area(dir_fd: int, name: str, updates: dict) -> None:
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


def hide_emulator_props(inst: Instance) -> None:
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
