# SPDX-License-Identifier: GPL-3.0-or-later
"""palemu's command line: the parser, and the commands in the modules beside this one.

common: what the commands share; instances: devices as things; running: starting and stopping;
inside: Android's apps, properties, shell and logs; doctor: the host check.
"""
import argparse
from typing import Optional

from .. import __version__, catalog
from ..client import DaemonError
from ..schema import ACTIONS
from . import common
from .common import daemon, die
from .controls import cmd_controls, cmd_location, cmd_macros, cmd_record, cmd_sync
from .voice import cmd_type, cmd_voice
from ..voice import pack
from .mcp import cmd_mcp
from .transfer import cmd_export, cmd_import
from .checkup import BOOT_S, cmd_report, cmd_selftest
from .doctor import cmd_doctor
from .update import cmd_update
from .inside import cmd_adb, cmd_app, cmd_log, cmd_prop, cmd_shell
from .instances import (cmd_clone, cmd_config, cmd_create, cmd_delete, cmd_devices, cmd_gsf, cmd_images, cmd_list,
                        cmd_wallpaper)
from .running import cmd_firewall, cmd_gui, cmd_session, cmd_show, cmd_start, cmd_status, cmd_stop, cmd_wait

BOOT_TIMEOUT_S = 180


def add_settings(p: argparse.ArgumentParser, create: bool = True) -> None:
    """Options for a new device's settings, each stored under its setting's name (schema.SETTINGS),
    where common.settings_from_args finds it."""
    p.add_argument("--name", help="display name")
    if create:
        p.add_argument("--android", choices=tuple(catalog.offered()),
                       help="Android version (default {}; a new version is downloaded first)".format(catalog.DEFAULT))
    p.add_argument("--width", type=int, help="Android's screen width in px (0 with --height 0: match the display)")
    p.add_argument("--height", type=int, help="Android's screen height in px")
    p.add_argument("--dpi", type=int, help="screen density")
    p.add_argument("--cpus", help="CPU limit in cores (default 2)")
    p.add_argument("--cpuset", help="pin to host CPUs (e.g. 0-3; all = not pinned)")
    p.add_argument("--memory", help="memory limit (default: half the PC's RAM, at most 6G)")
    p.add_argument("--device", dest="device_model", help="device model preset (see 'palemu devices')")
    p.add_argument("--zoom", help="window zoom in %% or 'auto'")
    p.add_argument("--close-action", dest="close_action", choices=ACTIONS)
    p.add_argument("--idle-action", dest="idle_action", choices=ACTIONS)
    p.add_argument("--shared-folder", dest="shared_folder", metavar="on|off|FOLDER",
                   help="the PC folder Android shows in its storage as PC (default on: ~/Palemu)")
    p.add_argument("--prop", action="append", metavar="KEY=VALUE", help="Android property override")
    p.add_argument("--no-launcher", action="store_true", help="don't create a desktop launcher")
    p.add_argument("--count", type=int, default=1, metavar="N",
                   help="make N instances in one go; with --name they are NAME 1, NAME 2, ...")


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="palemu",
                                description="Create and run Android devices with Waydroid (Android 13 to 17).")
    p.add_argument("-V", "--version", action="version", version="palemu " + __version__)
    p.add_argument("--from-menu", action="store_true", help=argparse.SUPPRESS)     # a desktop launcher's
    sub = p.add_subparsers(dest="cmd", metavar="COMMAND")
    _instance_commands(sub)
    _running_commands(sub)
    _inside_commands(sub)
    _host_commands(sub)
    return p


def _instance_commands(sub) -> None:
    sub.add_parser("list", help="list instances").set_defaults(fn=cmd_list)

    c = sub.add_parser("create", help="create a fresh instance on the Android version you pick "
                                      "(gets the next free number)")
    add_settings(c)
    c.set_defaults(fn=cmd_create)

    c = sub.add_parser("clone", help="copy an instance (0 or 'default' = stock Waydroid) with its apps, "
                                     "data and settings into a new one")
    c.add_argument("src", help="instance number or name; 0 or 'default' is stock Waydroid")
    c.add_argument("--keep-ids", action="store_true",
                   help="keep the source's device identity and Google sign-in (Google may see a stolen session)")
    add_settings(c, create=False)   # a copy runs its source's Android
    c.set_defaults(fn=cmd_clone)

    c = sub.add_parser("delete", help="delete instances and their data")
    c.add_argument("ids", nargs="+")
    c.add_argument("-y", "--yes", action="store_true")
    c.set_defaults(fn=cmd_delete)

    c = sub.add_parser("config", help="show or change instance settings")
    c.add_argument("id")
    c.add_argument("action", nargs="?", choices=("show", "get", "set", "prop"))
    c.add_argument("args", nargs="*")
    c.set_defaults(fn=cmd_config)

    c = sub.add_parser("images", help="Android images: list them, or fetch newer builds")
    c.add_argument("subaction", choices=("list", "update"))
    c.set_defaults(fn=cmd_images)

    c = sub.add_parser("wallpaper", help="set an instance's default wallpaper (JPEG or PNG)")
    c.add_argument("id")
    c.add_argument("image", nargs="?")
    c.add_argument("--clear", action="store_true", help="back to Android's own")
    c.set_defaults(fn=cmd_wallpaper)

    c = sub.add_parser("export", help="save a device to one file, to keep or move to another PC")
    c.add_argument("id")
    c.add_argument("file", nargs="?", help="where (default ~/<name>.palemu)")
    c.add_argument("--stop", action="store_true", help="stop the device first if it runs, without asking")
    c.set_defaults(fn=cmd_export)

    c = sub.add_parser("import", help="make a device from an exported file")
    c.add_argument("file")
    how = c.add_mutually_exclusive_group()
    how.add_argument("--copy", action="store_true", help="a new phone: same apps and data, sign in once")
    how.add_argument("--restore", action="store_true", help="the same phone, still signed in")
    c.add_argument("--name", help="its name here")
    c.add_argument("--no-launcher", action="store_true", help="don't create a desktop launcher")
    c.set_defaults(fn=cmd_import)

    c = sub.add_parser("gsf-id", help="print the Google Services Framework ID (for Play Store registration)")
    c.add_argument("id")
    c.set_defaults(fn=cmd_gsf)


def _running_commands(sub) -> None:
    c = sub.add_parser("start", help="start an instance and open its window (0 or 'default' = stock Waydroid)")
    c.add_argument("id")
    c.add_argument("--background", action="store_true", help="don't open the window")
    c.add_argument("--wait", action="store_true", help="wait until Android has booted")
    c.add_argument("--timeout", type=int, default=BOOT_TIMEOUT_S)
    c.set_defaults(fn=cmd_start)

    c = sub.add_parser("show", help="show an instance's window (starting it if needed)")
    c.add_argument("id")
    c.set_defaults(fn=cmd_show)

    c = sub.add_parser("stop", help="stop instances")
    c.add_argument("ids", nargs="*")
    c.add_argument("--all", action="store_true")
    c.set_defaults(fn=cmd_stop)

    c = sub.add_parser("status", help="daemon or instance status")
    c.add_argument("id", nargs="?")
    c.set_defaults(fn=cmd_status)

    c = sub.add_parser("wait", help="wait until an instance has booted")
    c.add_argument("id")
    c.add_argument("--timeout", type=int, default=BOOT_TIMEOUT_S)
    c.set_defaults(fn=cmd_wait)

    c = sub.add_parser("session", help=argparse.SUPPRESS)
    c.add_argument("id")
    c.add_argument("--background", action="store_true")
    c.set_defaults(fn=cmd_session)


def _inside_commands(sub) -> None:
    c = sub.add_parser("app", help="manage apps in an instance")
    asub = c.add_subparsers(dest="subaction", required=True)
    x = asub.add_parser("install")
    x.add_argument("id")
    x.add_argument("apk")
    x = asub.add_parser("remove")
    x.add_argument("id")
    x.add_argument("package")
    x = asub.add_parser("launch", help="open an app in the instance's window")
    x.add_argument("id")
    x.add_argument("package")
    x.add_argument("--own-window", action="store_true",
                   help="in a window of the app's own, without the toolbar (what it opens of other apps may not show)")
    x = asub.add_parser("list")
    x.add_argument("id")
    x = asub.add_parser("intent")
    x.add_argument("id")
    x.add_argument("action")
    x.add_argument("uri")
    c.set_defaults(fn=cmd_app)

    c = sub.add_parser("prop", help="get/set Android properties at runtime")
    psub = c.add_subparsers(dest="subaction", required=True)
    x = psub.add_parser("get")
    x.add_argument("id")
    x.add_argument("key")
    x = psub.add_parser("set")
    x.add_argument("id")
    x.add_argument("key")
    x.add_argument("value")
    c.set_defaults(fn=cmd_prop)

    c = sub.add_parser("adb", help="connect adb to an instance")
    c.add_argument("subaction", choices=("connect", "disconnect"))
    c.add_argument("id")
    c.set_defaults(fn=cmd_adb)

    c = sub.add_parser("shell", help="root shell inside an instance (uses sudo)")
    c.add_argument("id")
    c.add_argument("command", nargs=argparse.REMAINDER)
    c.set_defaults(fn=cmd_shell)

    c = sub.add_parser("logcat", help="Android logcat of an instance (uses sudo)")
    c.add_argument("id")
    c.add_argument("args", nargs=argparse.REMAINDER)
    c.set_defaults(fn=lambda o: cmd_shell(o, logcat=True))

    c = sub.add_parser("log", help="session log of an instance, or the daemon log")
    c.add_argument("id", nargs="?")
    c.add_argument("-n", "--lines", type=int, default=60)
    c.add_argument("-f", "--follow", action="store_true")
    c.add_argument("--window", action="store_true", help="dump and show the window proxy's state and recent messages")
    c.set_defaults(fn=cmd_log)


def _controls_command(sub) -> None:
    c = sub.add_parser("controls", help="game controls: keys and mouse buttons that touch Android, per app")
    acts = c.add_subparsers(dest="action", metavar="ACTION", required=True)
    for a, text in (("on", "switch a window's controls on"), ("off", "switch them off (F12 in the window)"),
                    ("toggle", "switch them on or off"), ("edit", "edit them on the window's picture"),
                    ("reload", "read its app's profile again"), ("hints", "show or hide where they are")):
        acts.add_parser(a, help=text).add_argument("id")
    acts.add_parser("list", help="the profiles there are")
    acts.add_parser("show", help="print a profile").add_argument("name", help="package name, or default")
    e = acts.add_parser("export", help="save a profile to a file")
    e.add_argument("name")
    e.add_argument("file", nargs="?")
    i = acts.add_parser("import", help="use a profile from a file for an app")
    i.add_argument("file")
    i.add_argument("name", help="package name, or default")
    acts.add_parser("delete", help="delete a profile").add_argument("name")
    c.set_defaults(fn=cmd_controls)


def _macros_command(sub) -> None:
    c = sub.add_parser("macros", help="macros: what was done on a device, played again")
    acts = c.add_subparsers(dest="action", metavar="ACTION", required=True)
    acts.add_parser("list", help="every macro: its id, name, game, length and shortcut")
    acts.add_parser("record", help="start recording in a window").add_argument("id")
    acts.add_parser("stop", help="stop recording or playing in a window").add_argument("id")
    p = acts.add_parser("play", help="play a macro in a window")
    p.add_argument("macro", help="its id or name")
    p.add_argument("id")
    p.add_argument("--loop", action="store_true", help="over and over, until stopped")
    r = acts.add_parser("rename", help="rename a macro")
    r.add_argument("macro")
    r.add_argument("name")
    acts.add_parser("delete", help="delete a macro").add_argument("macro")
    acts.add_parser("edit", help="open a macro's steps in $VISUAL / $EDITOR (or the desktop's editor)"
                    ).add_argument("macro")
    acts.add_parser("path", help="print where a macro's file is").add_argument("macro")
    e = acts.add_parser("export", help="save a macro to a file")
    e.add_argument("macro")
    e.add_argument("file", nargs="?")
    acts.add_parser("import", help="add a macro from a file").add_argument("file")
    c.set_defaults(fn=cmd_macros)


def _record_command(sub) -> None:
    c = sub.add_parser("record", help="start or stop recording a running device's screen (with its sound) "
                                      "into ~/Videos/Palemu")
    c.add_argument("id")
    c.set_defaults(fn=cmd_record)


def _location_command(sub) -> None:
    c = sub.add_parser("location", help="a running device's virtual location: where it is, and moving it "
                                        "(apps see a mock location)",
                       description="ACTION: show (the default), set PLACE, go PLACE [PLACE ...] "
                                   "[--speed walk|jog|bike|drive|M/S] [--loop|--bounce], speed S, "
                                   "natural on|off, on, off, stop, pause, resume; and the saved places: "
                                   "places (list them), save NAME (where the device is), forget NAME, "
                                   "home [NAME | --none] (where a device that has been nowhere starts)")
    c.add_argument("id")
    c.add_argument("action", nargs="?", default="show",
                   choices=("show", "set", "go", "speed", "natural", "on", "off", "stop", "pause", "resume",
                            "places", "save", "forget", "home"))
    c.add_argument("args", nargs=argparse.REMAINDER,
                   help="a PLACE is LAT,LON (e.g. 40.758,-73.9855) or a saved place's name")
    c.set_defaults(fn=cmd_location)


def _voice_commands(sub) -> None:
    c = sub.add_parser("voice", help="voice typing: hold a device window's mic button and speak (offline, "
                                     "on this PC)")
    c.add_argument("action", nargs="?", default="status", choices=("status", "setup", "remove", "on", "off", "look"))
    c.add_argument("model", nargs="?", metavar="CHOICE", choices=tuple(pack.MODELS) + ("capsule", "orb", "glow"),
                   help="for setup: medium (accurate, the default) or small (fast); for look: capsule, orb or glow")
    c.set_defaults(fn=cmd_voice)
    c = sub.add_parser("type", help="type text into a running device's text box in focus (English letters, "
                                    "digits and punctuation)")
    c.add_argument("id")
    # REMAINDER: text that starts with a "-" is text (cmd_type finds an --enter around it)
    c.add_argument("text", nargs=argparse.REMAINDER, help="what to type")
    c.add_argument("--enter", action="store_true", help="press Enter after it")
    c.set_defaults(fn=cmd_type)


def _host_commands(sub) -> None:
    _record_command(sub)
    _location_command(sub)
    _voice_commands(sub)
    c = sub.add_parser("mcp", help="a Model Context Protocol server on stdin/stdout, for AI agents: only "
                                   "devices with agent access set on")
    c.add_argument("--devices", help="only these devices (ids or names, comma-separated)")
    c.add_argument("--read-only", action="store_true", help="only tools that look, none that act")
    c.set_defaults(fn=cmd_mcp)
    _controls_command(sub)
    _macros_command(sub)
    c = sub.add_parser("sync", help="input sync: devices that do what the window in front does")
    c.add_argument("members", nargs="*", metavar="ID", help="two devices or more, or 'off'; none: show the group")
    c.set_defaults(fn=cmd_sync)
    sub.add_parser("doctor", help="check the host setup").set_defaults(fn=cmd_doctor)
    c = sub.add_parser("update", help="install a newer Palemu, if there is one")
    c.add_argument("--check", action="store_true", help="only say whether there is one")
    c.add_argument("--notify", choices=("on", "off"),
                   help="whether Palemu looks for new versions by itself, once a day (on by default)")
    c.set_defaults(fn=cmd_update)
    c = sub.add_parser("selftest", help="start a device and check that Android draws its screen")
    c.add_argument("id", nargs="?", help="the device (the first one by default)")
    c.add_argument("--background", action="store_true", help="don't open the window")
    c.add_argument("--keep", action="store_true", help="leave the device running when it works")
    c.add_argument("--timeout", type=int, default=BOOT_S)
    c.set_defaults(fn=cmd_selftest)
    c = sub.add_parser("report", help="write one file with what a problem report needs")
    c.add_argument("--stdout", action="store_true", help="print it instead")
    c.set_defaults(fn=cmd_report)
    c = sub.add_parser("firewall", help="whether your firewall blocks devices' network; allow (or deny) adding "
                                         "rules that let them through (needs root)")
    c.add_argument("answer", nargs="?", choices=("allow", "deny"))
    c.set_defaults(fn=cmd_firewall)
    sub.add_parser("devices", help="list device model presets").set_defaults(fn=cmd_devices)
    sub.add_parser("gui", help="open the instance manager window").set_defaults(fn=cmd_gui)


def resolve_refs(o: argparse.Namespace) -> None:
    """Turn instance references (number, name, 'default'/0) into ids."""
    if not any(getattr(o, a, None) for a in ("id", "ids", "src")):
        return
    d = daemon()
    if getattr(o, "id", None):
        o.id = d.resolve(o.id)
    if getattr(o, "ids", None):
        o.ids = [d.resolve(r) for r in o.ids]
    if getattr(o, "src", None):
        o.src = d.resolve(o.src)


def main(argv: Optional[list] = None) -> int:
    p = parser()
    o = p.parse_args(argv)
    if not getattr(o, "fn", None):
        p.print_help()
        return 0
    try:
        if o.from_menu:
            common.from_menu = getattr(o, "id", "")
        if o.cmd not in ("session",):
            resolve_refs(o)
        o.fn(o)
    except DaemonError as e:
        die(e)
    except KeyboardInterrupt:
        return 130
    return 0
