# SPDX-License-Identifier: GPL-3.0-or-later
"""The property files a start gives Android: stock's, the image's needs, the device model's, and the device's own."""
import configparser
import os

from .. import catalog, devices, gpu, stock
from ..instance import PROTECTED_PROP_RE
from . import armtrans, images, nvidia, webview
from .graphics import graphics_key
from .lxcconf import stock_args
from .rootfs import android_of, runs_stock_android
from .util import beneath, bind_file, log, write_atomic
from .wallpaper import WALLPAPER_IN_ANDROID, wallpaper_path


GRAPHICS_PROPS = ("ro.hardware.gralloc", "ro.hardware.egl", "ro.hardware.vulkan")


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
    (session/proxy/geometry.py follow_display). No prop may pin it then, stock's or the device's own."""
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
        eff["properties"]["ro.oem.build.fingerprint"] = (fp or "palemu") + ":" + webview.LAYER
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
    write_atomic(base, "\n".join(one_per_key(props)) + "\n")

    full = os.path.join(inst.dir, "waydroid.prop")
    t.helpers.images.make_prop(a, session, full)
    extra = ["palemu.instance=" + inst.id]
    # Device model: ro.product.waydroid.* win in Android's product property source order
    for k, v in list(dev_props.items()) + list(build.items()):
        extra.append("{}={}".format(k, v))
    if not matches_display(inst):
        extra += ["persist.waydroid.width=" + inst.get("width"), "persist.waydroid.height=" + inst.get("height")]
    if host_timezone():
        extra.append("persist.sys.timezone=" + host_timezone())
    with open(full) as f:
        lines = [p for p in f.read().split("\n") if p]
    write_atomic(full, "\n".join(one_per_key(lines + extra)) + "\n")
    bind_file(full, beneath(inst.rootfs, "vendor/waydroid.prop", create_dir=False))
