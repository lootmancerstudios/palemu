# SPDX-License-Identifier: GPL-3.0-or-later
"""What a device's settings may be: each setting's check, default and meaning, and the checks on
Android properties and adb keys.

Every value that reaches instance.cfg passes through here, from the command line, the GUI and the
daemon alike. Some settings and properties only root may turn on: they give Android root, and
Android runs in a privileged container (as with stock Waydroid), so root there is close to root
on the host.
"""
import math
import os
import re
from typing import Callable, Optional

from . import catalog, devices, gpu

# A setting's validator takes what the user gave and returns it normalised, or raises ValueError
Validator = Callable[[object], str]

PROP_KEY_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,96}$")
PROP_VALUE_MAX = 512
MAX_PROPS = 256         # per instance: each one is re-parsed on every List and start
MAX_PER_USER = 64       # instances a user may own, #0 not counted (the daemon holds to it)
# Android properties only root may set. They would give the instance owner root inside
# Android (adb root, a debuggable build), and Android runs in a privileged container
# (as with stock Waydroid), so root there is close to root on the host.
PROTECTED_PROP_RE = re.compile(
    r"^(ro\.debuggable|ro\.force\.debuggable|ro\.secure|ro\.adb\..*|service\.adb\..*|persist\.adb\..*"
    r"|persist\.service\.adb\..*|persist\.sys\.root_access|ro\.boot\..*|ro\.bootmode|ro\.kernel\..*"
    r"|ctl\..*|sys\.powerctl|selinux\..*|ro\.build\.selinux|security\..*)$")
CPUSET_RE = re.compile(r"^[0-9]+(-[0-9]+)?(,[0-9]+(-[0-9]+)?)*$")
MEM_RE = re.compile(r"^[0-9]+[KMG]?$")
ADB_KEY_RE = re.compile(r"^[A-Za-z0-9+/]{100,4096}={0,2}( [A-Za-z0-9@._+-]{1,128})?$")   # adbkey.pub: base64 user@host
ACTIONS = ("stop", "freeze", "none")
ARM = ("houdini", "libndk", "none")
CLIPBOARD = ("focus", "always", "off")
WHEEL_ZOOM = ("ctrl", "wheel", "off")
PERFORMANCE = ("low", "balanced", "high", "custom")
CONTROLS = ("on", "off")


def host_memory_bytes() -> int:
    """The host's RAM; 8 GB if /proc/meminfo can't tell."""
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return 8 * 1024 ** 3


def default_cpus() -> str:
    return str(min(2, os.cpu_count() or 2))


def default_memory() -> str:
    """A new device's memory limit: half the PC's RAM, 6 GB at most and 2 GB at least. A game can
    use 2 GB or more by itself, and past the limit Android's memory goes to swap."""
    return "{}G".format(min(6, max(2, host_memory_bytes() // 1024 ** 3 // 2)))


def preset_values(name: str) -> dict:
    """The CPU and memory a performance preset stands for, sized to this PC; {} for custom.
    Balanced has a new device's memory (default_memory); High allows more, up to 8 GB."""
    cores = os.cpu_count() or 2
    ram_g = max(1, host_memory_bytes() // 1024 ** 3)
    if name == "low":
        return {"cpus": str(min(2, cores)), "memory": "3G" if ram_g > 6 else "2G"}
    if name == "balanced":
        return {"cpus": str(min(4, cores)), "memory": default_memory()}
    if name == "high":
        return {"cpus": str(min(8, cores)), "memory": "{}G".format(min(8, max(2, ram_g // 2)))}
    return {}


def preset_of(cpus: str, memory: str) -> str:
    """The preset these limits are, or custom."""
    for name in PERFORMANCE[:-1]:
        v = preset_values(name)
        if v["cpus"] == cpus and v["memory"] == memory:
            return name
    return "custom"


def _bool(v) -> str:
    s = str(v).strip().lower()
    if s in ("1", "true", "yes", "on"):
        return "true"
    if s in ("0", "false", "no", "off"):
        return "false"
    raise ValueError("expected a boolean, got '{}'".format(v))


def _uint(maxv: int) -> Validator:
    """A validator taking a whole number from 0 to maxv."""
    def f(v) -> str:
        n = int(str(v).strip())
        if n < 0 or n > maxv:
            raise ValueError("expected 0..{}, got {}".format(maxv, n))
        return str(n)
    return f


def _cpus(v) -> str:
    s = str(v).strip()
    try:
        n = float(s)
    except ValueError:
        raise ValueError("cpus must be a number of cores, e.g. 2")
    if not math.isfinite(n) or n < 0.25 or n > 1024:
        raise ValueError("cpus must be a number of cores from 0.25 to 1024")
    return ("%g" % n)


CPU_MAX = 4095     # highest CPU number a cpuset may name (Linux's NR_CPUS is at most 8192)


def _cpuset(v) -> str:
    s = str(v).strip().lower()
    if s and s != "all" and not CPUSET_RE.match(s):
        raise ValueError("cpuset must look like 0-3,8, or be all")
    if s and s != "all":
        # bounded: the daemon expands the set into a list (and Android's cpuinfo) at start
        for part in s.split(","):
            lo, _, hi = part.partition("-")
            if int(hi or lo) > CPU_MAX or int(lo) > int(hi or lo):
                raise ValueError("cpuset CPUs must be in order and at most {}".format(CPU_MAX))
    return s


def _memory(v) -> str:
    s = str(v).strip().upper()
    if s.endswith("B"):
        s = s[:-1]
    if not MEM_RE.match(s):
        raise ValueError("memory must look like 4G or 3072M")
    mult = {"K": 1024, "M": 1024 ** 2, "G": 1024 ** 3}.get(s[-1], 1)
    if int(s.rstrip("KMG")) * mult < 512 * 1024 ** 2:
        raise ValueError("memory must be at least 512M")
    return s


def _zoom(v) -> str:
    s = str(v).strip().lower().rstrip("%")
    if s in ("", "auto"):
        return "auto"
    try:
        n = int(round(float(s)))
    except (OverflowError, ValueError):     # "inf", "nan", words
        n = 0
    if n < 25 or n > 200:
        raise ValueError("zoom must be auto or 25-200 (%)")
    return str(n)


def _device(v) -> str:
    s = str(v).strip()
    if s not in devices.PRESETS:
        raise ValueError("unknown device model '{}' (see 'palemu devices')".format(s))
    return s


def _gpu(v) -> str:
    s = str(v).strip().lower()
    if s not in ("auto", "software") and not gpu.PCI_RE.match(s):
        raise ValueError("expected auto, software or a GPU's PCI address (see 'palemu doctor')")
    return s


def _choice(options: tuple) -> Validator:
    """A validator taking one of options, in any case."""
    def f(v) -> str:
        s = str(v).strip().lower()
        if s not in options:
            raise ValueError("expected one of {}".format(", ".join(options)))
        return s
    return f


def _name(v) -> str:
    s = str(v).strip()
    if not s or len(s) > 64 or any(c in s for c in "\n\r\t"):
        raise ValueError("display name must be 1-64 printable characters")
    return s


def _shared_folder(v) -> str:
    """on, off, or a folder's full path (sharedfolder.py says which may be shared, when it is)."""
    s = str(v).strip()
    if s.lower() in ("on", "off"):
        return s.lower()
    if not s.startswith("/") or len(s) > 1024 or any(ord(c) < 32 for c in s):
        raise ValueError("shared_folder is on, off or a folder's full path")
    return os.path.normpath(s)


def numbered_names(base: Optional[str], count: int, taken=()) -> list:
    """The names of count devices made in one go. One keeps the name given. Several are "base 1",
    "base 2" and so on, passing over names already in use (devices of one name can't be told
    apart by it). Without a name each is None: named after its number, as ever. ValueError if a
    name would be too long."""
    if not base or count < 2:
        return [base or None] * max(count, 1)
    used = {str(t).strip().lower() for t in taken}
    names, n = [], 1
    while len(names) < count:
        name = "{} {}".format(base.strip(), n)
        if name.lower() not in used:
            names.append(_name(name))
        n += 1
    return names


# User-editable settings: key -> (validator, default, description).
# A callable default is evaluated when read (host-dependent defaults).
SETTINGS = {
    "name": (_name, None, "display name"),
    "width": (_uint(16384), "1280", "Android screen width in pixels; 0 = match the display"),
    "height": (_uint(16384), "720", "Android screen height in pixels; 0 = match the display"),
    "dpi": (_uint(1000), "240", "screen density"),
    "cpus": (_cpus, default_cpus, "CPU limit in cores, e.g. 2"),
    "cpuset": (_cpuset, "", "pin to host CPUs, e.g. 0-3; all = not pinned; empty = as many as cpus, the "
               "least used at start (unless cpus covers every host CPU)"),
    "memory": (_memory, default_memory, "memory limit, e.g. 4G"),
    "device_model": (_device, "waydroid", "device model preset (see 'palemu devices')"),
    "zoom": (_zoom, "auto", "window zoom in % (25-200) or auto (fit the screen)"),
    "close_action": (_choice(ACTIONS), "stop", "what closing the window does: stop|freeze|none"),
    "idle_action": (_choice(ACTIONS), "freeze", "what Android idle-suspend does: freeze|stop|none"),
    "root": (_bool, "false", "Root: Magisk in the instance (restart)"),
    "system_writable": (_bool, "false", "Android system partition is writable; turning it off drops "
                        "the changes made meanwhile (restart)"),
    "arm_translation": (_choice(ARM), "houdini", "runs ARM apps: houdini|libndk|none (restart)"),
    "clipboard": (_choice(CLIPBOARD), "focus", "host clipboard for Android: focus (readable only while "
                  "its window has focus)|always|off (restart)"),
    "wheel_zoom": (_choice(WHEEL_ZOOM), "ctrl", "mouse wheel pinches to zoom in Android (games, maps): ctrl "
                   "(Ctrl+wheel)|wheel (the wheel alone)|off (restart)"),
    "controls": (_choice(CONTROLS), "on", "game controls: keys and mouse buttons that touch Android, set up "
                 "from the window's toolbar (F12 switches them off while playing) (restart)"),
    "agent": (_choice(("on", "off")), "off", "AI agent access: `palemu mcp` may see and use this device "
              "(its screen, taps and keys, apps, macros and controls) while its window is open"),
    "cast": (_choice(("on", "off")), "off", "cast to TVs: the device finds the Chromecasts and Google TVs on "
             "this PC's network and may reach those (only on Cast's ports), nothing else on it"),
    "android": (_choice(tuple(catalog.VERSIONS)), catalog.DEFAULT,
                "Android version: " + "|".join(catalog.VERSIONS) + " (chosen at creation)"),
    "gpu": (_gpu, "auto", "graphics: auto (the GPU that shows the desktop, if usable; NVIDIA if none does) | "
            "software | a GPU's PCI address, listed by doctor (restart)"),
    "desktop_apps": (_bool, "false", "create desktop entries for this instance's apps"),
    "eco": (_choice(("on", "off")), "on", "eco mode: while its window isn't the one in front, the device "
            "gets a smaller share of the CPU (at most half its cores); full speed again when clicked, and "
            "while a macro or input sync drives it"),
    "fps_counter": (_choice(("on", "off")), "off", "show frames per second on the picture"),
    "mute": (_choice(("off", "background", "on")), "off", "its sound on the PC: off (it plays) | background "
             "(silent while its window isn't the one in front) | on (always silent); Android's own volume "
             "is left alone"),
    "shared_folder": (_shared_folder, "on", "a PC folder shown in Android's storage as PC, to move files in and "
                      "out: on (Palemu in your home folder, the same for every device) | off | a folder's full path"),
    "performance": (_choice(PERFORMANCE), "custom", "a preset for cpus and memory, sized to this PC: "
                    "low|balanced|high, or custom (restart)"),
}

# Settings fixed when the instance is created: Android data can't move to another version
CREATE_ONLY = {"android"}

# Settings only root may turn on. Each gives Android root (Magisk) or a writable system
# partition, and Android runs in a privileged container, so either is close to host root.
# Turning them off stays open to the owner.
ADMIN_SETTINGS = {"root", "system_writable"}

# Settings that only take effect at the next start
RESTART_SETTINGS = {"width", "height", "dpi", "cpus", "cpuset", "memory", "device_model",
                    "system_writable", "root", "arm_translation", "gpu", "clipboard", "wheel_zoom",
                    "controls", "performance"}


# What a new device is when its creator doesn't say otherwise: a portrait phone, as setup's first
# device. Written into the device at creation, so it is the device's own and not SETTINGS's
# defaults, which devices made earlier without a size still follow (a 1280x720 tablet)
NEW_DEVICE = {"width": "720", "height": "1600", "dpi": "320", "device_model": "pixel_7"}


def setting_default(key: str) -> str:
    """A setting's default, worked out now if it depends on the host."""
    d = SETTINGS[key][1]
    return d() if callable(d) else d


def validate_setting(key: str, value, trusted: bool = True) -> str:
    """trusted: the caller is root (may turn on ADMIN_SETTINGS)."""
    if key not in SETTINGS:
        raise ValueError("unknown setting '{}' (known: {})".format(key, ", ".join(sorted(SETTINGS))))
    value = SETTINGS[key][0](value)
    if not trusted and key in ADMIN_SETTINGS and value == "true":
        raise ValueError("'{}' can only be turned on by root".format(key))
    return value


def validate_adb_key(key) -> str:
    """An adb public key (~/.android/adbkey.pub): one line, nothing a shell or adbd could misread."""
    key = str(key).strip()
    if not ADB_KEY_RE.match(key):
        raise ValueError("not an adb public key")
    return key


def validate_prop(key: str, value: str, trusted: bool = False) -> str:
    """trusted: the caller is root (may set protected properties)."""
    if not PROP_KEY_RE.fullmatch(key):      # match would let a line break at the end through
        raise ValueError("invalid property name '{}'".format(key))
    # lowercased: the config file stores keys lowercased, so RO.DEBUGGABLE would become ro.debuggable
    if not trusted and PROTECTED_PROP_RE.match(key.lower()):
        raise ValueError("property '{}' can only be set by root".format(key))
    # One printable line: str.splitlines(), which the prop files have been read with, also breaks
    # on \x1c-\x1e, \x85 and \u2028, so "x\x1cro.debuggable=1" would become a protected prop of its
    # own. No '%': stock Waydroid's config parser would read it as an interpolation.
    if len(value) > PROP_VALUE_MAX or not value.isprintable() or "%" in value:
        raise ValueError("property values must be one printable line of at most {} characters, without '%'"
                         .format(PROP_VALUE_MAX))
    return value
