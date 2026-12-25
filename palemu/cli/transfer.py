# SPDX-License-Identifier: GPL-3.0-or-later
"""`palemu export` and `palemu import`: a device as one file (daemon/transfer.py).

The daemon reads and writes the device's data, as root. The user's own game controls and macros
travel beside it in the same file: this side gathers them into a small tar the daemon puts in (it
keeps those for the device's apps), and on import gets them back and adds them to the user's.
"""
import os
import sys
import tarfile
import tempfile

from .. import controlmap as cm
from .. import macrostore as ms
from .. import paths
from ..client import DaemonError, stop_session
from .common import daemon, die

EXT = ".palemu"


def build_extras(path: str) -> int:
    """The user's controls and macros, as the small tar export sends along. Returns how many."""
    n = 0
    with tarfile.open(path, "w") as tf:
        for folder, prefix, suffix in ((cm.profiles_dir(), "user/controls/", ".json"),
                                       (ms.macros_dir(), "user/macros/", ms.EXT)):
            try:
                names = sorted(os.listdir(folder))
            except OSError:
                continue
            for name in names:
                full = os.path.join(folder, name)
                if name.endswith(suffix) and os.path.isfile(full) and not os.path.islink(full):
                    tf.add(full, prefix + name, recursive=False)
                    n += 1
    return n


def merge_extras(path: str) -> tuple:
    """The controls and macros an imported device brought, added to the user's: a profile only
    for an app without one here, a macro unless an identical one exists. A macro gets a new id
    here, so the profiles' macro controls are pointed at it. Returns (profiles, macros) added."""
    found = {"controls": [], "macros": []}
    try:
        with tarfile.open(path, "r:") as tf:
            for member in tf:
                parts = member.name.split("/")
                if member.isreg() and member.size <= 4 << 20 and len(parts) == 3 and parts[0] == "user" \
                        and parts[1] in found:
                    found[parts[1]].append((parts[2], tf.extractfile(member).read().decode("utf-8", "replace")))
    except (tarfile.TarError, OSError):
        return 0, 0
    existing = {_same(m): m.id for m in (ms.load(x.id) for x in ms.list_all() if not x.error) if m}
    here, macros = {}, 0             # a macro's id in the file -> its id here
    for name, text in found["macros"]:
        if not name.endswith(ms.EXT):
            continue
        try:
            m = ms.parse(text)
            if _same(m) not in existing:
                m.id, m.shortcut = "", None      # a new macro here; its key stays free
                ms.save(m, text)
                existing[_same(m)] = m.id
                macros += 1
            here[name[:-len(ms.EXT)]] = existing[_same(m)]
        except (ms.MacroError, OSError):
            continue
    profiles = 0
    for name, text in found["controls"]:
        pkg = name[:-5]
        try:
            if name.endswith(".json") and cm.valid_name(pkg) and cm.load(pkg) is None:
                controls = cm.parse(text)
                for c in controls:
                    c.macro = here.get(c.macro, c.macro)
                cm.save(pkg, controls)
                profiles += 1
        except (cm.ProfileError, OSError):
            continue
    return profiles, macros


def _same(m) -> tuple:
    """What makes two macros the same one: the name and every step."""
    return m.name, tuple((t, tuple(w)) for t, w in m.events)


def cmd_export(o) -> None:
    d = daemon()
    info = d.get(o.id)
    path = os.path.abspath(os.path.expanduser(o.file or os.path.join("~", _file_name(info["name"]))))
    if os.path.isdir(path):
        path = os.path.join(path, _file_name(info["name"]))
    if info["state"] != "STOPPED":
        if not getattr(o, "stop", False):
            # asked only of someone at a terminal; the app asks itself, then says --stop
            if not (sys.stdin.isatty() and sys.stdout.isatty()):
                die("#{} is running: stop it first, or add --stop".format(o.id))
            if input("#{} is running: stop it to export it? [Y/n] ".format(o.id)).strip().lower() \
                    not in ("", "y", "yes"):
                die("not exported")
        print("Stopping #{}...".format(o.id))
        stop_session(o.id)
        if d.get(o.id)["state"] != "STOPPED":
            d.stop(o.id)
    print("Exporting #{} “{}” to {} (this can take a few minutes)...".format(o.id, info["name"], path))
    with tempfile.TemporaryDirectory() as tmp:
        extras = os.path.join(tmp, "extras.tar")
        build_extras(extras)
        try:
            size = d.export_device(o.id, path, extras)
        except DaemonError as e:
            die(e)              # what was at path before is still there
        except OSError as e:
            die("can't write {}: {}".format(path, e.strerror))
    print("Saved {} ({}).".format(path, _human(size)))
    print("It holds the device's sign-ins: keep it as private as an unlocked phone.")


def cmd_import(o) -> None:
    path = os.path.abspath(os.path.expanduser(o.file))
    if not os.path.isfile(path):
        die("no such file: " + path)
    mode = "restore" if o.restore else "copy" if o.copy else None
    if mode is None:
        if not sys.stdin.isatty():
            die("say --copy (a new phone: sign in once, safe beside the original) or --restore (the same phone)")
        print("Import as:\n  1. a copy: a new phone with the same apps and data; sign in to Google once.\n"
              "     Safe to use beside the device it came from.\n"
              "  2. a restore: the same phone, still signed in. Don't use it while the original runs.")
        mode = "restore" if input("[1/2, default 1] ").strip() == "2" else "copy"
    print("Importing {} as a {} (this can take a few minutes)...".format(os.path.basename(path), mode))
    opts = {"mode": mode}
    if o.name:
        opts["name"] = o.name
    d = daemon()
    with tempfile.TemporaryDirectory() as tmp:
        extras = os.path.join(tmp, "extras.tar")
        try:
            result = d.import_device(path, extras, opts)
        except DaemonError as e:
            die(e)
        profiles, macros = merge_extras(extras)
    iid = result["id"]
    info = d.get(iid)
    if not o.no_launcher:
        from ..session import desktop
        desktop.write_launcher(iid, info["name"])
    print("Imported as #{} “{}”.".format(iid, info["name"]))
    if profiles or macros:
        print("Added {} game controls profile{} and {} macro{}.".format(
            profiles, "" if profiles == 1 else "s", macros, "" if macros == 1 else "s"))
    if result.get("warning"):
        print("Note: " + result["warning"] + ".")
    if mode == "copy":
        print("It's a new phone: sign in to the Play Store once on it.")
    print("Start it with: palemu start {}".format(iid))


def _file_name(name: str) -> str:
    return paths.safe_name(name, "device") + EXT


def _human(n: int) -> str:
    for unit in ("bytes", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return "{:.1f} {}".format(n, unit) if unit != "bytes" else "{} bytes".format(n)
        n /= 1024
    return str(n)
