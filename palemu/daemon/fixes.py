# SPDX-License-Identifier: GPL-3.0-or-later
"""Fixes to files in Android's images, for one mount only.

Each fix finds a known build of a file by its hash (or an exact byte pattern), and binds a patched
copy over it in the mounted root: the image itself is never changed, and an unknown build is left
alone. Reads of guest files are bounded, as the files come from layers Android can write.
"""
import hashlib
import os
import stat
from typing import BinaryIO, Optional

from ..instance import Instance, sound_name
from .cpus import HOUDINI_FEATURES, cpu_count, cpuinfo_text
from .util import bind_mount, log, open_beneath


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
# A sound server remembers a stream's volume and mute by its application's name, and Waydroid's
# audio HAL calls itself "Waydroid" on every device: one muted, the next sound of all of them would
# be. Its PulseAudio client takes properties from the environment, which Android's services get
# from init (the container's own environment doesn't reach them: init's first stage clears it).
SOUND_RC = """on early-init
    export PULSE_PROP_OVERRIDE_application.name "{name}"
"""
# Bounded reads of guest files, each well above the known builds' sizes
HWC_MAX = 1 << 20           # the HWCs are under 1 MB
LIBRARY_MAX = 16 << 20      # ANGLE and libndk_translation are under 9 MB
INIT_MAX = 16 << 20         # init is about 3 MB
INIT_RC_MAX = 64 << 10
CONTEXTS_MAX = 1 << 20
HOSTS_MAX = 16 << 20
NOP, CALL_SIZE = b"\x90", 5    # x86_64: a near call is 5 bytes
HWC_NVIDIA_ROUNDTRIP_AT = 0x61131   # where the roundtrip goes in the pinned NVIDIA build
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


def open_guest(inst: Instance, rel: str) -> Optional[BinaryIO]:
    """A file of Android's root, opened beneath it so no link in a writable layer can lead out;
    None if there is none. Anything but a regular file is refused."""
    try:
        fd = open_beneath(inst.rootfs, rel, os.O_RDONLY | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    src = os.fdopen(fd, "rb")
    if not stat.S_ISREG(os.fstat(src.fileno()).st_mode):
        src.close()
        raise RuntimeError("{} is not a regular file".format(os.path.basename(rel)))
    return src


def apply_edits(data: bytes, edits) -> bytes:
    """data with each (file offset, hex bytes) of edits written over it."""
    out = bytearray(data)
    for offset, new in edits:
        new = bytes.fromhex(new)
        out[offset:offset + len(new)] = new
    return bytes(out)


def bind_patched(inst: Instance, src: BinaryIO, data: bytes, name: str, mode: int) -> None:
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


# -- the display ------------------------------------------------------------------------------

def fix_hwc(inst: Instance) -> None:
    """Backport startup fixes to known HWC binaries."""
    src = open_guest(inst, "vendor/lib64/hw/hwcomposer.waydroid.so")
    if src is None:
        return
    with src:
        data = src.read(HWC_MAX)
        sha = hashlib.sha256(data).hexdigest()
        offset = HWC_THREADPOOL_CALLS.get(sha)
        if offset is None:
            return
        # NOP the call to configureRpcThreadpool(1, true) in hwc_binder_thread. The composer
        # service already configured four threads; shrinking its pool races startup and aborts.
        # https://github.com/WayDroid-ATV/android_hardware_waydroid/commit/bb49e333f3abb604f0eccba20168337117b754e8
        data = data[:offset] + NOP * CALL_SIZE + data[offset + CALL_SIZE:]
        if sha == HWC_NVIDIA_SHA:
            at = HWC_NVIDIA_ROUNDTRIP_AT
            data = data[:at] + HWC_NVIDIA_ROUNDTRIP + data[at + len(HWC_NVIDIA_ROUNDTRIP):]
        bind_patched(inst, src, data, "hwcomposer.waydroid.so", 0o644)
        log.info("%s: applied display startup fixes", inst.id)


def fix_angle(inst: Instance) -> None:
    """Unreal Engine games on an NVIDIA renderer use the ESSL 1 name of the video texture
    extension in ESSL 3 shaders; ANGLE rejects them and the game quits when a video starts.
    Patch known ANGLE builds to accept it."""
    src = open_guest(inst, "system/lib64/libGLESv2_angle.so")
    if src is None:
        return
    with src:
        data = src.read(LIBRARY_MAX)
        edits = ANGLE_PATCHES.get(hashlib.sha256(data).hexdigest())
        if edits is None:
            return
        bind_patched(inst, src, apply_edits(data, edits), "libGLESv2_angle.so", 0o644)
        log.info("%s: ANGLE accepts Unreal Engine's video shaders", inst.id)


# -- init and the runtime ---------------------------------------------------------------------

def init_without_nnp(data: bytes) -> Optional[bytes]:
    """init with its prctl(PR_SET_NO_NEW_PRIVS, 1) turned into prctl(0, 1), an EINVAL init does
    not check; None unless the call is there exactly once."""
    i = data.find(INIT_NNP)
    if i < 0 or data.find(INIT_NNP, i + 1) >= 0:
        return None
    return data[:i + 1] + b"\0" + data[i + 2:]


def fix_init(inst: Instance) -> None:
    """Waydroid's first-stage init on Android 16 and newer sets no_new_privs, which every app
    inherits; Android never does, and pairip-protected apps crash on purpose when they see it.
    Older images leave it to LXC (lxcconfig turns that off)."""
    src = open_guest(inst, "system/bin/init")
    if src is None:
        return
    with src:
        data = init_without_nnp(src.read(INIT_MAX))
        if data is None:
            return
        bind_patched(inst, src, data, "init", 0o755)
        log.info("%s: init no longer sets no_new_privs", inst.id)


def write_zygote_restart_rc(inst: Instance) -> None:
    """In the instance's own lower layer: unlike waydroid-init.rc's contents, it works on every image."""
    d = os.path.join(inst.dir, "overlay/system/etc/init")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "zygote_restart.rc"), "w") as f:
        f.write(ZYGOTE_RESTART_RC)


def write_sound_rc(inst: Instance) -> None:
    """In the instance's own lower layer: the device's sound gets a name of its own (SOUND_RC)."""
    d = os.path.join(inst.dir, "overlay/system/etc/init")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "palemu_sound.rc"), "w") as f:
        f.write(SOUND_RC.format(name=sound_name(inst.id)))


def fix_heap(inst: Instance) -> None:
    """waydroid-init sizes the Dalvik heap from sysinfo(), the host's RAM, not the container's limit:
    over 15 GB it picks 640m. ART's large object space reserves that much again in the low 4 GB,
    at a random spot that can fill the 1-2 GB range where Berberis maps translated code, and ARM
    games abort once that fills. Cap it at 512m, its pick for 3 to 15 GB, right after it runs."""
    # ponytail: 512m only makes that rarer (the space can still land in the range); the full fix is
    # -XX:LargeObjectSpace=map in dalvik.vm.extra-opts if it still happens (=disabled crashes zygote).
    src = open_guest(inst, "vendor/etc/init/waydroid-init.rc")
    if src is None:
        return
    with src:
        data = src.read(INIT_RC_MAX)
        if data.count(WAYDROID_INIT_EXEC) != 1:
            return
        data = data.replace(WAYDROID_INIT_EXEC, WAYDROID_INIT_EXEC + b"    setprop dalvik.vm.heapsize 512m\n")
        bind_patched(inst, src, data, "waydroid-init.rc", 0o644)


def fix_ndk_translation(inst: Instance) -> None:
    """Backport Android 17's non-fatal guest sp restoration in Berberis ExecuteGuestCall to
    known Android 11-16 libndk_translation.so builds."""
    src = open_guest(inst, "system/lib64/libndk_translation.so")
    if src is None:
        return
    with src:
        data = src.read(LIBRARY_MAX)
        patch = NDK_TRANSLATION_PATCHES.get(hashlib.sha256(data).hexdigest())
        if patch is None:
            return
        bind_patched(inst, src, apply_edits(data, (patch,)), "libndk_translation.so", 0o644)
        log.info("%s: applied libndk_translation ExecuteGuestCall fix", inst.id)


# -- what apps can see of the emulator --------------------------------------------------------

ISA_PROP_CONTEXTS = (
    b"\nro.dalvik.vm.isa. u:object_r:dalvik_prop:s0\n"
    b"ro.dalvik.vm.isa.arm u:object_r:dalvik_prop:s0 exact string\n"
    b"ro.dalvik.vm.isa.arm64 u:object_r:dalvik_prop:s0 exact string\n"
)


def fix_property_contexts(inst: Instance) -> None:
    """Put ro.dalvik.vm.isa.* in their own property file (dalvik_prop, unused elsewhere),
    so replacing that file after boot hides them from apps while system_server keeps its mapping
    (propareas.py)."""
    if getattr(inst, "get", lambda _: "")("arm_translation") == "none":
        return
    src = open_guest(inst, "system/etc/selinux/plat_property_contexts")
    if src is None:
        return
    with src:
        data = src.read(CONTEXTS_MAX + 1)
        if len(data) > CONTEXTS_MAX:
            raise ValueError("plat_property_contexts is too large")
        if b"ro.dalvik.vm.isa.arm " in data:
            return
        bind_patched(inst, src, data + ISA_PROP_CONTEXTS, "plat_property_contexts", 0o644)


def fix_cpuinfo(inst: Instance) -> None:
    """Bind the fake ARM64 cpuinfo over Houdini's cpuinfo templates in /system/etc (cpus.py)."""
    for name, features in HOUDINI_FEATURES.items():
        data = cpuinfo_text(cpu_count(inst), features).encode()
        try:
            fd = open_beneath(inst.rootfs, "system/etc/" + name, os.O_RDONLY | os.O_NONBLOCK)
        except FileNotFoundError:
            continue
        with os.fdopen(fd, "rb") as src:
            if stat.S_ISREG(os.fstat(src.fileno()).st_mode):
                bind_patched(inst, src, data, name, 0o644)


def write_hosts(inst: Instance, ip: str) -> None:
    """Resolve the UTS hostname locally: Unity games can look it up on their main thread."""
    fd = open_beneath(inst.rootfs, "system/etc/hosts", os.O_RDONLY | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as src:
        if not stat.S_ISREG(os.fstat(src.fileno()).st_mode):
            raise ValueError("hosts is not a regular file")
        data = src.read(HOSTS_MAX + 1)
        if len(data) > HOSTS_MAX:
            raise ValueError("hosts file is too large")
        entry = "{} palemu-{}\n".format(ip, inst.id.replace("_", "-")).encode()
        bind_patched(inst, src, entry + data, "hosts", 0o644)
