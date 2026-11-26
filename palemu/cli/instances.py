# SPDX-License-Identifier: GPL-3.0-or-later
"""Commands on devices as things: list, create, clone, delete, config, images, wallpaper, GSF ID."""
import os
import sys

from .. import devices
from ..client import DaemonError, stop_session
from ..schema import MAX_PER_USER, RESTART_SETTINGS, SETTINGS, numbered_names
from ..session import desktop
from .common import ACTIVE, daemon, die, print_table, settings_from_args, stop_stock

PROP_PREFIX = "prop:"
UNCERTIFIED_URL = "https://www.google.com/android/uncertified"


def cmd_list(o) -> None:
    d = daemon()
    items = sorted(d.list(), key=lambda x: int(x["index"]))
    desktop.cleanup_launchers([i["id"] for i in items])
    rows = [("#", "NAME", "ANDROID", "STATE", "IP", "SCREEN", "DEVICE", "LIMITS")]
    for i in items:
        size = "display" if "0" in (i["width"], i["height"]) else "{}x{}".format(i["width"], i["height"])
        screen = "{}@{}".format(size, i["dpi"])
        lim = "{} cpu, {}".format(i["cpus"], i["memory"])
        pin = i.get("pinned") or i["cpuset"]
        if pin:
            lim += ", cpus " + pin
        rows.append((i["id"], i["name"], i.get("android") or "?", i["state"], i["ip"], screen,
                     devices.label(i["device_model"]), lim))
    print_table(rows)


def cmd_devices(o) -> None:
    for key, (label, kind, values) in devices.PRESETS.items():
        detail = "{} ({})".format(values["model"], kind) if values else ""
        print("{:18} {:28} {}".format(key, label, detail))


# -- making and removing ----------------------------------------------------------------------

def cmd_create(o) -> None:
    d = daemon()
    opts = settings_from_args(o)
    names = _names(d, opts, o.count)
    _create_each(d, o, opts, names)


def cmd_clone(o) -> None:
    d = daemon()
    src = o.src
    opts = settings_from_args(o)
    opts["clone_from"] = src
    opts["reset_ids"] = "false" if o.keep_ids else "true"
    names = _names(d, opts, o.count)
    if src in ("0", "default"):
        stop_stock()
    if src == "default":
        label = "stock Waydroid"
    else:
        info = d.get(src)
        label = "#{} “{}”".format(src, info["name"])
        if info["state"] != "STOPPED":
            print("Stopping {} first...".format(label))
            stop_session(src)
            if d.get(src)["state"] != "STOPPED":
                d.stop(src)
    print("Cloning {}...".format(label))
    _create_each(d, o, opts, names, cloned=True)


def _names(d, opts: dict, count: int) -> list:
    """The names of the count instances to make (schema.numbered_names), checked before any is."""
    if count < 1:
        die("--count is 1 or more")
    items, me = d.list(), str(os.getuid())
    room = MAX_PER_USER - sum(1 for i in items if i["id"] != "0" and i.get("owner_uid", me) == me)
    if count > 1 and count > room and me != "0":
        die("--count {}: there is room for {} more (a user has {} at most)".format(count, max(room, 0), MAX_PER_USER))
    try:
        return numbered_names(opts.get("name"), count, [i["name"] for i in items])
    except ValueError as e:
        die(e)


def _create_each(d, o, opts: dict, names: list, cloned: bool = False) -> None:
    """Make an instance for each name, one after another (the daemon makes one at a time anyway),
    saying how far it is; the first that fails ends it, with what was made."""
    made = []
    for n, name in enumerate(names, 1):
        if name is not None:
            opts["name"] = name
        if len(names) > 1:
            print("{} of {}...".format(n, len(names)))
        try:
            iid = d.create(opts)
        except DaemonError as e:
            if made:
                print("Made {} of {} before that: {}".format(
                    len(made), len(names), ", ".join("#" + i for i in made)), file=sys.stderr)
            die(e)
        made.append(iid)
        info = d.get(iid)
        if not o.no_launcher:
            desktop.write_launcher(iid, info["name"])
        print("Created instance #{} “{}” (IP {}).".format(iid, info["name"], info["ip"]))
    one = made[0] if len(made) == 1 else "ID"
    if cloned and not o.keep_ids:
        print("Device identity will be reset on first start. If this is a GAPPS image, register the new\n"
              "GSF ID afterwards: palemu gsf-id {}  ->  {}".format(one, UNCERTIFIED_URL))
    print("Start {} with: palemu start {}".format("it" if len(made) == 1 else "one", one))


def cmd_delete(o) -> None:
    d = daemon()
    if any(iid in ("0", "default") for iid in o.ids):
        die("#0 is your stock Waydroid; it can't be deleted")
    for iid in o.ids:
        if not o.yes:
            ans = input("Delete instance #{} and ALL its data? [y/N] ".format(iid))
            if ans.strip().lower() not in ("y", "yes"):
                continue
        stop_session(iid)
        try:
            d.delete(iid)
        except DaemonError as e:
            die(e)
        desktop.remove_launcher(iid)
        print("Deleted #{}.".format(iid))


# -- settings ---------------------------------------------------------------------------------

def cmd_config(o) -> None:
    d = daemon()
    if o.action in (None, "show"):
        return _show_config(d.get(o.id))
    if o.action == "get":
        info = d.get(o.id)
        key = o.args[0] if o.args else die("config get KEY")
        print(info.get(key, info.get(PROP_PREFIX + key, "")))
        return
    values = _config_values(o)
    try:
        d.set_config(o.id, values)
    except DaemonError as e:
        die(e)
    if "name" in values and os.path.exists(desktop.launcher_path(o.id)):
        desktop.write_launcher(o.id, values["name"])
    state = d.get(o.id)["state"]
    if state in ACTIVE and (set(values) & RESTART_SETTINGS or any(k.startswith(PROP_PREFIX) for k in values)):
        print("Saved. Restart the instance for the change to take effect.")
    else:
        print("Saved.")


def _show_config(info: dict) -> None:
    for k in SETTINGS:
        print("{:15} {:12} # {}".format(k, info.get(k, ""), SETTINGS[k][2]))
    props = {k[len(PROP_PREFIX):]: v for k, v in info.items() if k.startswith(PROP_PREFIX)}
    for k, v in sorted(props.items()):
        print("prop {} = {}".format(k, v))
    if info.get("shared_status"):
        print("shared folder: not shared now: {}".format(info["shared_status"]))


def _config_values(o) -> dict:
    """What `config set` or `config prop` asks to change."""
    if o.action == "set":
        if len(o.args) < 2 or len(o.args) % 2:
            die("config set KEY VALUE [KEY VALUE ...]")
        return dict(zip(o.args[::2], o.args[1::2]))
    if len(o.args) != 2:
        die("config prop KEY VALUE   (empty VALUE removes it)")
    return {PROP_PREFIX + o.args[0]: o.args[1]}


def cmd_wallpaper(o) -> None:
    d = daemon()
    if not o.clear and not o.image:
        die("give an image, or --clear")
    try:
        d.set_wallpaper(o.id, None if o.clear else os.path.abspath(o.image))
    except (OSError, DaemonError) as e:
        die(e)
    print("Saved. Shown at the next start, until a wallpaper is picked inside Android.")


def cmd_gsf(o) -> None:
    gid = daemon().gsf_id(o.id)
    if not gid:
        die("no GSF ID yet (is it a GAPPS image, running and booted? Google services may need a minute)")
    print(gid)
    print("Register it at {} to use the Play Store.".format(UNCERTIFIED_URL), file=sys.stderr)


# -- images -----------------------------------------------------------------------------------

def cmd_images(o) -> None:
    d = daemon()
    if o.subaction == "update":
        print("Looking for newer builds of your devices' Android versions (downloads can take a while)...")
        done = d.update_images()
        print("Updated: Android " + ", ".join(done.split(",")) if done else "Everything is up to date.")
        return
    rows = [("SET", "ANDROID", "SIZE", "USED BY")]
    for i in sorted(d.images(), key=lambda i: (i.get("android", ""), i.get("built", ""))):
        android = i.get("android") or ("stock" if i.get("stock") == "true" else "?")
        users = " ".join("#" + u for u in i["used_by"].split(",") if u) or "-"
        rows.append((i["id"] + (" (stock)" if i["current"] == "true" else ""), android,
                     "{:.1f} GB".format(int(i["size"]) / 1024 ** 3), users))
    print_table(rows)
