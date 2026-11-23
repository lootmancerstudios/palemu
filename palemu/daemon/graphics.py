# SPDX-License-Identifier: GPL-3.0-or-later
"""How a device renders at a start.

On a GPU (Android's DRM node is its render node), on NVIDIA's driver through a guest build, or in
software. The last two draw into buffers of a hidden vkms device of ours, which no desktop shows.
"""
import glob
import os
import shutil
import threading

from .. import catalog, gpu
from ..instance import Instance
from . import nvidia
from .rootfs import android_of
from .util import read_text, run


VKMS_DEVICE = "/sys/kernel/config/vkms/palemu"
_vkms_lock = threading.Lock()   # starts run in parallel


def render_for(inst: Instance) -> tuple:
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


def vkms_card() -> str:
    """Our vkms device's node, made on first use: Android renders on the CPU into its buffers,
    which minigbm can map for any use. Its one output is disconnected, so no desktop shows it,
    and our udev rule (loaded before it appears) tags it for GNOME to leave alone."""
    d = VKMS_DEVICE
    with _vkms_lock:
        try:
            enabled = read_text(d + "/enabled").strip() == "1"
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
    cards = glob.glob("/sys/devices/faux/palemu/drm/card*")
    if not cards:
        raise RuntimeError("software rendering needs the kernel's vkms module")
    node = "/dev/dri/" + os.path.basename(cards[0])
    # Android's apps open it with their own uids: the instance gets a node of its own, open to
    # all inside (private_nodes)
    return node


# The renderers #0 shares with stock Waydroid's own rendering (its pick of GPU, or software)
STOCK_GRAPHICS = ("gpu auto", "software")


def graphics_key(inst: Instance, mode: str) -> str:
    """Which renderer the apps' shader caches of this start come from."""
    return "gpu " + inst.get("gpu") if mode == "gpu" else mode
