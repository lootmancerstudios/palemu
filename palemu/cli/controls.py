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


def cmd_location(o) -> None:
    """`palemu location ID [ACTION ...]`: a device's virtual location."""
    from .. import location
    args = list(o.args)
    opts = {"--loop": "loop", "--bounce": "bounce"}
    mode = next((opts[a] for a in args if a in opts), None)
    speed = None
    if "--speed" in args:
        i = args.index("--speed")
        if i + 1 >= len(args):
            die("--speed what? (walk, jog, bike, drive or metres a second)")
        speed = args[i + 1]
        del args[i:i + 2]
    args = [a for a in args if a not in opts]
    a = o.action
    try:
        if a == "show":
            return _show_location(o.id, location)
        if a in ("places", "save", "forget", "home"):
            return _places(o.id, a, args, location)
        if a == "set" and len(args) == 1:
            line = "set " + location.point_text(*location.resolve(args[0]))
        elif a == "go" and args:
            line = "go " + " ".join(location.point_text(*location.resolve(p)) for p in args)
            line += " " + mode if mode else ""
        elif a == "speed" and len(args) == 1:
            location.parse_speed(args[0])
            line = "speed " + args[0].lower()
        elif a == "natural" and args in (["on"], ["off"]):
            line = "natural " + ("1" if args == ["on"] else "0")
        elif a in ("on", "off", "stop", "pause", "resume") and not args:
            line = a
        else:
            die("usage: palemu location ID [set PLACE | go PLACE ... [--speed S] [--loop|--bounce] | "
                "speed walk|jog|bike|drive|M/S | natural on|off | on | off | stop | pause | resume | "
                "places | save NAME | forget NAME | home [NAME | --none]]; a PLACE is LAT,LON or a saved "
                "place's name")
    except ValueError as e:
        die(e)
    if speed is not None:
        try:
            location.parse_speed(speed)
        except ValueError as e:
            die(e)
        send_control(o.id, "location speed " + speed.lower())
    send_control(o.id, "location " + line)


def _places(iid: str, action: str, args: list, location) -> None:
    """The saved places (every device's): list them, save where the device is, forget one."""
    if action == "places" and not args:
        places = location.load_places()
        if not places:
            print("No saved places yet: palemu location {} save NAME keeps where it is.".format(iid))
        for p in places:
            print("{:30.30} {:.6f},{:.6f}{}".format(p["name"], p["lat"], p["lon"], "  (home)" if p.get("home") else ""))
        return
    if action == "home" and not args:
        home = location.home_place()
        print("Home is \u201c{}\u201d: a device that has been nowhere starts there.".format(home["name"]) if home
              else "No home place: palemu location {} home NAME makes a saved place the home.".format(iid))
        return
    if action == "home" and args == ["--none"]:
        location.set_home(None)
        print("No place is the home now.")
        return
    name = " ".join(args)
    if not name:
        die("{} which place? (a name)".format(action))
    if action == "home":
        if not location.set_home(name):
            die("no saved place {!r} (palemu location {} places)".format(name, iid))
        print("\u201c{}\u201d is the home: a device that has been nowhere starts there.".format(name))
        return
    if action == "forget":
        if not location.remove_place(name):
            die("no saved place {!r} (palemu location {} places)".format(name, iid))
        print("Forgot \u201c{}\u201d.".format(name))
        return
    s = location.read_state(iid) or location.load_saved(iid)
    if "lat" not in s:
        die("#{} isn't anywhere yet: set a place first".format(iid))
    place = location.add_place(name, s["lat"], s["lon"])        # ValueError: cmd_location's
    print("Saved \u201c{}\u201d at {:.6f},{:.6f}.".format(place["name"], place["lat"], place["lon"]))


def _show_location(iid: str, location) -> None:
    s = location.read_state(iid)
    if s is None:                   # its window isn't open: what it was left at
        saved = location.load_saved(iid)
        s = dict(saved, on=False)
        resumes = bool(saved.get("on")) and "lat" in saved
    else:
        resumes = False
    if "lat" not in s:
        home = location.home_place()
        print("#{} location: off (nowhere yet{})".format(
            iid, "; starts at \u201c{}\u201d, the home".format(home["name"]) if home else ""))
        return
    where = "{:.6f}, {:.6f}".format(s["lat"], s["lon"])
    if not s.get("on"):
        print("#{} location: {} (last at {})".format(iid, "not running; on again when it starts" if resumes
                                                     else "off", where))
        return
    print("#{} location: {} (±{:g} m)".format(iid, where, s.get("accuracy", 0)))
    speed = s.get("preset", "walk")
    if speed == "custom":
        speed = "{:g} km/h".format(round(float(s.get("speed", 0)) * 3.6, 1))
    state = "moving at {:.1f} km/h, heading {:.0f}°".format(float(s.get("now", 0)) * 3.6, float(s.get("heading", 0))) \
        if s.get("moving") else "standing"
    print("{}{} · speed {} · natural movement {}".format(
        state, " (paused)" if s.get("paused") else "", speed, "on" if s.get("natural", True) else "off"))
    if s.get("route"):
        left = ""
        if "left" in s:
            left = " ({} left{})".format(location.estimate_text(float(s["left"]), float(s.get("speed", 1.4))),
                                         "" if s.get("mode", "once") == "once" else " in this pass")
        print("{} point{} to go{}{}".format(len(s["route"]), "" if len(s["route"]) == 1 else "s", left,
                                            "" if s.get("mode", "once") == "once" else ", then " + s["mode"]))
