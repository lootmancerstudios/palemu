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
