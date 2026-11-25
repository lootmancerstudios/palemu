# SPDX-License-Identifier: GPL-3.0-or-later
"""`palemu controls`: game controls profiles, and the controls of a running device's window."""
import os
import shlex
import sys

from .. import controlmap as cm
from .. import windowcontrol
from .common import die

LIVE = ("on", "off", "toggle", "edit", "reload", "hints")


def send_control(iid: str, line: str) -> None:
    """One line to a running device's window (its proxy's control socket)."""
    if not windowcontrol.send(iid, line):
        die("#{}'s window isn't open (start it first)".format(iid))


def cmd_controls(o) -> None:
    a = o.action
    if a in LIVE:
        send_control(o.id, "controls " + a)
        return
    if a == "list":
        names = cm.names()
        if not names:
            print("No controls profiles yet: open a game, then the toolbar's game controls button.")
        for name in names:
            try:
                n = len(cm.load(name) or [])
                print("{:40} {} control{}".format(name, n, "" if n == 1 else "s"))
            except (OSError, cm.ProfileError) as e:
                print("{:40} broken: {}".format(name, e))
        return
    name = o.name
    if not cm.valid_name(name):
        die("not a package name: " + name)
    if a in ("show", "export"):
        try:
            controls = cm.load(name)
        except (OSError, cm.ProfileError) as e:
            die(e)
        if controls is None:
            die("no profile for " + name)
        text = cm.dumps(controls)
        if a == "export" and o.file:
            with open(o.file, "w", encoding="utf-8") as f:
                f.write(text)
            print("Saved to " + o.file)
        else:
            sys.stdout.write(text)
    elif a == "import":
        try:
            with open(o.file, encoding="utf-8") as f:
                controls = cm.parse(f.read(1 << 20))
            print("Saved to " + cm.save(name, controls))
        except (OSError, cm.ProfileError) as e:
            die(e)
        print("Open windows pick it up with: palemu controls reload <device>")
    elif a == "delete":
        try:
            os.unlink(cm.profile_path(name))
        except FileNotFoundError:
            die("no profile for " + name)
        print("Deleted the controls for " + name)


def cmd_sync(o) -> None:
    """`palemu sync`: show the input sync group, set it, or end it."""
    from .. import syncgroup
    from .common import daemon
    if not o.members:
        ids = syncgroup.read()
        print("Input sync: " + (" ".join("#" + i for i in ids) if ids else "off"))
        return
    ids = [] if o.members == ["off"] else [daemon().resolve(r) for r in o.members]
    if ids and len(ids) < 2:
        die("give two devices or more (or 'off')")
    ids = syncgroup.write(ids)
    print("Input sync: " + (" ".join("#" + i for i in ids) + " (the window in front leads)" if ids else "off"))


def cmd_macros(o) -> None:
    """`palemu macros`: the macros, and recording and playing them in a running window."""
    from .. import macrostore as ms
    a = o.action
    if a in ("record", "stop"):
        send_control(o.id, "macro " + a)
        return
    if a == "list":
        macros = ms.list_all()
        if not macros:
            print("No macros yet: the macros button on a device's toolbar records one.")
        for m in macros:
            if m.error:
                print("{}  can't be read: {}".format(m.id, m.error))
                continue
            print("{}  {:30.30} {:28.28} {:>7.1f} s  {}".format(
                m.id, m.name, m.app or "any app", m.length_ms() / 1000, cm.label(m.shortcut) if m.shortcut else ""))
        return
    if a in ("edit", "path"):
        ref = o.macro
        found = None if ms.ID_RE.fullmatch(ref) else ms.find(ref)
        path = ms.path_for(ref) if ms.ID_RE.fullmatch(ref) else found and ms.path_for(found.id)
        if not path or not os.path.exists(path):
            die("no macro {!r} (palemu macros list)".format(ref))
        if a == "path":
            print(path)
            return
        editor = os.environ.get("VISUAL") or os.environ.get("EDITOR")
        cmd = shlex.split(editor) + [path] if editor else ["xdg-open", path]
        os.execvp(cmd[0], cmd)
    if a == "import":
        try:
            with open(o.file, encoding="utf-8") as f:
                m = ms.parse(f.read(ms.READ_MAX))
            m.created = ""
            m.id, m.shortcut = "", None          # a new macro here; shortcuts are set in the window
            ms.save(m)
        except (OSError, ms.MacroError) as e:
            die(e)
        print("Imported \u201c{}\u201d as {}".format(m.name, m.id))
        return
    m = ms.find(o.macro)
    if m is None:
        die("no macro {!r} (palemu macros list; names shared by two need the id)".format(o.macro))
    if a == "play":
        send_control(o.id, "macro play {}{}".format(m.id, " loop" if o.loop else ""))
    elif a == "rename":
        try:
            ms.update(m.id, name=o.name)
        except ms.MacroError as e:
            die(e)
        print("Renamed to \u201c{}\u201d".format(o.name))
    elif a == "delete":
        ms.delete(m.id)
        print("Deleted \u201c{}\u201d".format(m.name))
    elif a == "export":
        text = ms.dumps(m)
        if o.file:
            with open(o.file, "w", encoding="utf-8") as f:
                f.write(text)
            print("Saved to " + o.file)
        else:
            sys.stdout.write(text)


def cmd_record(o) -> None:
    """`palemu record <id>`: the window's record button, from the command line."""
    send_control(o.id, "record")
    print("Recording of #{} started or stopped: the window shows ● REC while it records.".format(o.id))
