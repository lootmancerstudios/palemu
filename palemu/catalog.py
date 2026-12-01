# SPDX-License-Identifier: GPL-3.0-or-later
"""The Android versions a device can run, where their images come from, and what each image
needs to run in a Palemu container.

Every version comes with Google Play: in the image itself, or added as a layer ("gapps").
"""

_OFFICIAL = ("https://ota.waydro.id/system/lineage/waydroid_x86_64/GAPPS.json",
             "https://ota.waydro.id/vendor/waydroid_x86_64/MAINLINE.json")


def _atv(channel: str) -> tuple:
    """The OTA feeds of a WayDroid-ATV channel: (system, vendor)."""
    base = "https://waydroid-atv.github.io/ota/" + channel
    return (base + "/system/lineage/waydroid_x86_64/GAPPS.json", base + "/vendor/waydroid_x86_64/MAINLINE.json")


# MindTheGapps 14.0.0 also serves Android 15: 15.0.0's GSF hides the gservices provider
MTG14 = ("https://github.com/s1204IT/MindTheGappsBuilder/releases/download/20250330/"
         "MindTheGapps-14.0.0-x86_64-20250330.zip",
         "ea6738b4908c1290447f610f365e84d46ca894c9a65eef90b83030d769990d7f")

# Google-signed Play services 26.11.36 (minSdk 35), split by the image maintainer for GitHub.
GMS16 = ("https://raw.githubusercontent.com/WayDroid-ATV/android_vendor_gapps/"
         "74fba8f15987263635734e366db45683f534f72f/x86_64/proprietary/product/apex/"
         "com.google.android.gmssystem.prodvic.apex.",
         ("9204dfbdb593e072c19d52d3077420f88ad609a77554a7add2c0ae3957f0ad9f",
          "e6ae55457363cd0641c4090e22992dbc0fdc4293d12f7c2485e6688ce189ce8c"))

# key -> settings of that version:
#   sdk          API level both images must report
#   ota          (system channel, vendor channel, version): newest build of that version
#   zip          (url, sha256, built): one pinned zip holding system.img and vendor.img
#   gb           approximate download size, for display
#   gapps        "image" (built in) | "mtg14" (MindTheGapps layer) | "gms_apex" (unpack the image's GMS APEX)
#   provision    the image has no setup wizard of its own: mark the device set up after first boot
#   software     how it renders on the CPU: stock Waydroid's way (gralloc.default, the default),
#                "vkms" (see gpu.VKMS_PROPS): 17 has no gralloc.default mapper, and 14's hwcomposer
#                can't show gralloc.default buffers; or False: it can't (15's hwcomposer shows
#                none of the CPU-mappable buffers its image's grallocs make)
#   nvidia       guest build for the NVIDIA path (see daemon/nvidia.py), or None
#   props        Android properties the image always needs; nvidia_props on the NVIDIA path,
#                software_props on the vkms path
#   loop         apexd needs loop devices in the container
#   videodev     ueventd needs /sys/class/video4linux on the host
#   webview64    the image's 32-bit-preferred WebView runs 64-bit (daemon/webview.py): its 32-bit
#                renderers die on this Android's bionic
#   community    not Waydroid's own image: a community build of a newer LineageOS (label())
#   experimental shown as such, and only where a version is typed (palemu create --android):
#                the app's own list is the versions that fully work (shown())
#   retired      no longer offered for new devices; devices made with it keep running
#   adb_switch   the image ships USB debugging off: the daemon switches it on after each boot
#   host_clipboard  the image links its clipboard to the PC's (Waydroid's ClipboardService change);
#                False: text copied on the PC never reaches Android
VERSIONS = {
    # 11 needs minigbm's buffer modifiers and the timestamp property before ANGLE initializes.
    "11": dict(sdk=30, ota=_OFFICIAL + ("18.1",), gb=1.1, nvidia="full13", retired=True,
               nvidia_props={"service.sf.present_timestamp": "0", "ro.hardware.gralloc": "minigbm_gbm_mesa"}),
    # qemu.hw.mainkeys: no navigation bar (the toolbar has Back, Home and Recents)
    "13": dict(sdk=33, ota=_OFFICIAL + ("20.0",), gb=1.4, nvidia="full13", props={"qemu.hw.mainkeys": "1"}),
    "14": dict(sdk=34, gb=1.1, gapps="mtg14", provision=True, software="vkms", nvidia="venus", loop=True,
               community=True, experimental=True, host_clipboard=False,
               zip=("https://github.com/WayDroid-ATV/waydroid-builds/releases/download/20260125/"
                    "lineage-21.0-20260125-UNOFFICIAL-waydroid_x86_64.zip",
                    "68019da4e0629d9cb1ba5abb0ec385091a2172e441aec78768f7e473d6f581eb", "20260125"),
               props={"gralloc.override": "0", "ro.hardware.gralloc": "minigbm_gbm_mesa"},
               software_props={"ro.hardware.gralloc": "minigbm_generic"}),
    # 15 to 17 omit normal ADB; 16 and 17's temporary trade-in ADB (no shell) stops when setup finishes.
    "15": dict(sdk=35, gb=1.2, gapps="mtg14", software=False, nvidia="venus", experimental=True, loop=True,
               community=True, host_clipboard=False,
               zip=("https://huggingface.co/datasets/Minhmc2077/My_Binary_Build/resolve/main/"
                    "LineageOS-22.2-WayDroidx86_64-Vanilla.zip",
                    "3febfdb12f7a930315272df102b9907ffc65fc21570e5b6d005bbd4de7f6685c", "20261005"),
               props={"ro.gralloc.override": "0", "ro.hardware.gralloc": "minigbm_gbm_mesa", "qemu.hw.mainkeys": "1",
                      "persist.sys.usb.config": "adb"}),
    "16": dict(sdk=36, ota=_atv("a16-qpr2") + ("23.2",), gb=1.6, nvidia="venus", loop=True, webview64=True,
               community=True,
               # RGBX breaks Codec2's ByteBuffer YUV conversion (Unity's video player).
               props={"qemu.hw.mainkeys": "1", "persist.sys.usb.config": "adb",
                      "debug.ffmpeg-codec2.pixel_format": "YUV_420"},
               nvidia_props={"ro.waydroid.override_props": "0"}),
    "17": dict(sdk=37, ota=_atv("a17-qpr0") + ("24.0",), gb=1.7, nvidia="venus", community=True,
               gapps="gms_apex", loop=True, videodev=True, software="vkms", webview64=True,
               adb_switch=True, props={"qemu.hw.mainkeys": "1", "persist.sys.usb.config": "adb"},
               nvidia_props={"ro.waydroid.override_props": "0", "debug.hwui.renderer": "skiavk"}),
}
DEFAULT = "13"


def get(key: str, field: str, default=None):
    """A version's field; default also for a version we don't offer (stock's Android 10, or
    None: not known yet)."""
    return VERSIONS.get(key, {}).get(field, default)


def key_for_sdk(sdk: int):
    """The version an image of this API level is, or None (e.g. stock Waydroid on Android 10)."""
    for k, v in VERSIONS.items():
        if v["sdk"] == sdk:
            return k
    return None


def offered() -> list:
    """The versions a new device can run."""
    return [k for k in VERSIONS if not get(k, "retired")]


def shown() -> list:
    """The versions the app offers: those that fully work."""
    return [k for k in offered() if not get(k, "experimental")]


def label(key: str) -> str:
    """How a version is named where one is picked: the default is the one to pick."""
    if key == DEFAULT:
        note = " (recommended)"
    elif get(key, "experimental"):
        note = " (experimental)"
    elif get(key, "community"):
        note = " (community build)"
    else:
        note = ""
    return "Android {}{}".format(key, note)


def about(key: str) -> str:
    """A line on what picking this version means, beside its download size."""
    size = "About {:.1f} GB to download the first time".format(get(key, "gb"))
    if not get(key, "community"):
        return size
    lines = ["A community build, not Waydroid's own: newer, and less tried."]
    if get(key, "host_clipboard", True) is False:
        lines.append("Text copied on the PC can't be pasted in it.")
    return " ".join(lines) + " " + size
