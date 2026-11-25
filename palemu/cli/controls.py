# SPDX-License-Identifier: GPL-3.0-or-later
"""`palemu controls`: game controls profiles, and the controls of a running device's window."""
import os
import socket
import sys

from .. import controlmap as cm
from .. import paths
from .common import die

LIVE = ("on", "off", "toggle", "edit", "reload", "hints")


def send_control(iid: str, line: str) -> None:
    """One line to a running device's window (its proxy's control socket)."""
    path = os.path.join(paths.user_runtime_dir(iid), "control")
    s = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    try:
        s.sendto(line.encode() + b"\n", path)
    except (FileNotFoundError, ConnectionRefusedError):
        die("#{}'s window isn't open (start it first)".format(iid))
    except OSError as e:
        die(e)
    finally:
        s.close()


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
    """`palemu macros`: the apps' macros, and recording and playing them in a running window."""
    from .. import macrostore as ms
    a = o.action
    if a in ("record", "stop"):
        send_control(o.id, "macro " + a)
        return
    if a == "play":
        send_control(o.id, "macro play {}{}".format(o.slot, " loop" if o.loop else ""))
        return
    if a == "list":
        names = ms.names()
        if not names:
            print("No macros yet: the record button on a device's toolbar makes one.")
        for name in names:
            for slot, m in sorted(ms.load(name).items()):
                print("{:40} F{:<3} {:>5} events  {:.1f} s".format(name, slot, len(m.events), m.length_ms() / 1000))
        return
    if not cm.valid_name(o.name):
        die("not a package name: " + o.name)
    macros = ms.load(o.name)
    if a == "delete":
        if o.slot not in macros:
            die("{} has no macro on F{}".format(o.name, o.slot))
        del macros[o.slot]
        ms.save(o.name, macros)
        print("Deleted F{} of {}".format(o.slot, o.name))
    elif a == "export":
        text = ms.dumps(macros)
        if o.file:
            with open(o.file, "w", encoding="utf-8") as f:
                f.write(text)
            print("Saved to " + o.file)
        else:
            sys.stdout.write(text)
    elif a == "import":
        try:
            with open(o.file, encoding="utf-8") as f:
                macros.update(ms.parse(f.read(8 << 20)))
            print("Saved to " + ms.save(o.name, macros))
        except (OSError, ms.MacroError) as e:
            die(e)
