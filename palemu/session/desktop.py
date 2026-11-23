# SPDX-License-Identifier: GPL-3.0-or-later
"""Desktop entries for instances.

Each instance gets a launcher whose desktop-file id equals the app_id the
Wayland proxy assigns to its window ("palemu.<id>"), so GNOME shows
every instance as its own app. #0 runs stock Waydroid's data, so its launcher
is named plain "Waydroid" and stock's own entry is hidden for the user: one
Waydroid icon, which opens #0. (Overriding stock's entry under its own id
instead doesn't work: GNOME Shell's app grid keeps launching the old one.) Per-app entries are opt-in and namespaced
("palemu.<id>.<pkg>.desktop") so they never collide with the stock
instance's "waydroid.<pkg>.desktop" files.
"""
import functools
import os
import re
import shlex
import shutil
import stat
import sys

from .. import paths

APP_ICON = "palemu"         # our icon in the icon theme (data/icons): devices, and apps without one


@functools.lru_cache(maxsize=None)      # a PATH search per app entry otherwise
def _exec_prefix() -> list:
    """How a desktop entry runs palemu: the installed command, or this copy's Python."""
    exe = shutil.which("palemu")
    if exe:
        return [exe]
    pp = os.path.dirname(paths.PKG_DIR)
    return ["env", "PYTHONPATH=" + pp, sys.executable, "-m", "palemu"]


# Android's package name format. Names come from the guest, which may be compromised: anything
# else could break out of a file name or an Exec= line, so such apps get no entry.
PACKAGE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z][A-Za-z0-9_]*)+$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


def valid_package(pkg) -> bool:
    return isinstance(pkg, str) and len(pkg) <= 255 and bool(PACKAGE_RE.match(pkg))


def _cmd(*args: str) -> str:
    """An Exec= line running palemu with args."""
    # '%' starts a field code in Exec= and must be doubled
    return " ".join(shlex.quote(a) for a in list(_exec_prefix()) + list(args)).replace("%", "%%")


def _escape(v: str) -> str:
    """A value for a localestring key: no control characters (a newline would start a new key)."""
    return _CONTROL_RE.sub(" ", str(v).replace("\\", "\\\\"))


def _write_entry(p: str, text: str, since: float = 0) -> None:
    """Write a desktop entry whole (never seen half-written), and only if it changed or is older
    than since: every write makes the app grid reload."""
    try:
        with open(p) as f:
            if f.read() == text and os.fstat(f.fileno()).st_mtime >= since:
                return
    except FileNotFoundError:
        pass
    tmp = p + ".tmp"
    with open(tmp, "w") as f:
        f.write(text)
    os.replace(tmp, p)


def launcher_path(iid: str) -> str:
    return os.path.join(paths.user_applications_dir(), "palemu.{}.desktop".format(iid))


STOCK_LAUNCHER = "Waydroid.desktop"   # stock Waydroid's entry, hidden while #0 exists
MARK = "X-Palemu=true"           # our override, so uninstall removes only that


def hide_stock_launcher() -> None:
    """Hide stock's Waydroid icon for this user: #0's is the Waydroid icon. A window of stock
    Waydroid run by hand still gets its name and icon from this entry."""
    p = os.path.join(paths.user_applications_dir(), STOCK_LAUNCHER)
    text = ("[Desktop Entry]\nType=Application\nName=Waydroid\nExec=waydroid\nIcon=waydroid\n"
            "NoDisplay=true\n" + MARK + "\n")
    try:
        with open(p) as f:
            old = f.read()
        if old == text or MARK not in old.splitlines():
            return      # done, or the user's own override
    except FileNotFoundError:
        os.makedirs(paths.user_applications_dir(), exist_ok=True)
    with open(p, "w") as f:
        f.write(text)


def write_launcher(iid: str, name: str) -> str:
    """The device's launcher in the app menu; returns its path."""
    os.makedirs(paths.user_applications_dir(), exist_ok=True)
    text = "\n".join([
        "[Desktop Entry]",
        "Type=Application",
        "Name=" + ("Waydroid" if iid == "0" else "{} (Palemu)".format(_escape(name))),
        "Comment=Android device #{} (Palemu)".format(iid),
        "Exec=" + _cmd("start", iid),
        "Icon=" + ("waydroid" if iid == "0" else APP_ICON),     # #0 is stock Waydroid's own device
        "Categories=X-WayDroid-App;",
        "StartupWMClass=palemu.{}".format(iid),
        "Actions=stop;",
        "",
        "[Desktop Action stop]",
        "Name=Stop instance",
        "Exec=" + _cmd("stop", iid),
        "",
    ])
    p = launcher_path(iid)
    _write_entry(p, text)
    return p


def cleanup_launchers(existing_ids: list) -> None:
    """Remove launchers of instances that no longer exist. With #0, stock's Waydroid icon is hidden."""
    d = paths.user_applications_dir()
    keep = set(existing_ids)
    if "0" in keep:
        hide_stock_launcher()
    try:
        names = os.listdir(d)
    except FileNotFoundError:
        return
    for f in names:
        if f.startswith("palemu.") and f.endswith(".desktop"):
            iid = f[len("palemu."):-len(".desktop")].split(".")[0]
            if iid not in keep:
                try:
                    os.unlink(os.path.join(d, f))
                except OSError:
                    pass


def remove_launcher(iid: str) -> None:
    for p in [launcher_path(iid)] + app_entries(iid):
        try:
            os.unlink(p)
        except FileNotFoundError:
            pass


def app_entries(iid: str) -> list:
    """The device's app entries in the app menu."""
    d = paths.user_applications_dir()
    prefix = "palemu.{}.".format(iid)
    own = os.path.basename(launcher_path(iid))      # matches the prefix too, but isn't an app's
    try:
        return [os.path.join(d, f) for f in os.listdir(d)
                if f.startswith(prefix) and f.endswith(".desktop") and f != own]
    except FileNotFoundError:
        return []


def write_app_entry(iid: str, inst_name: str, app: dict, icons_dir: str) -> None:
    """An app menu entry for one of Android's apps, with its icon."""
    pkg = app.get("packageName")
    if not valid_package(pkg):
        return
    if not any(c.strip() == "android.intent.category.LAUNCHER" for c in app.get("categories", [])):
        remove_app_entry(iid, pkg)
        return
    p = os.path.join(paths.user_applications_dir(), "palemu.{}.{}.desktop".format(iid, pkg))
    icon, icon_at = own_icon(iid, pkg, icons_dir)
    text = "\n".join([
        "[Desktop Entry]",
        "Type=Application",
        "Name={} ({})".format(_escape(app.get("name", pkg)), _escape(inst_name)),
        "Exec=" + _cmd("app", "launch", iid, pkg),
        "Icon=" + icon,
        "Categories=X-WayDroid-App;",
        "StartupWMClass=palemu.{}.{}".format(iid, pkg),
        "",
    ])
    # an app update rewrites its icon under the same name: the grid reloads it with the entry
    _write_entry(p, text, icon_at)


ICON_MAX = 1 << 20
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def icons_dir(iid: str) -> str:
    base = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    return os.path.join(base, "palemu", "icons", str(iid))


def own_icon(iid: str, pkg: str, android_icons: str) -> tuple:
    """(path, mtime) of the app's icon, copied out of Android's data into ours; (APP_ICON, 0)
    without one. Android writes its icons directory: an entry pointing in there would have the
    desktop open whatever Android puts under that name, such as a FIFO that hangs its icon loader
    or a link to one of the user's files. Only a small regular PNG is copied, never followed."""
    src = os.path.join(android_icons, pkg + ".png")
    dst = os.path.join(icons_dir(iid), pkg + ".png")
    try:
        fd = os.open(src, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return APP_ICON, 0
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > ICON_MAX:
            return APP_ICON, 0
        try:
            if os.stat(dst).st_mtime == st.st_mtime:
                return dst, st.st_mtime          # copied already
        except OSError:
            pass
        with os.fdopen(os.dup(fd), "rb") as f:
            data = f.read(ICON_MAX + 1)
        if len(data) > ICON_MAX or not data.startswith(PNG_MAGIC):
            return APP_ICON, 0
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        tmp = dst + ".tmp"
        with open(tmp, "wb") as f:
            f.write(data)
        os.utime(tmp, (st.st_mtime, st.st_mtime))
        os.replace(tmp, dst)
        return dst, st.st_mtime
    except OSError:
        return APP_ICON, 0
    finally:
        os.close(fd)


def remove_app_entry(iid: str, pkg: str) -> None:
    if not valid_package(pkg):
        return
    p = os.path.join(paths.user_applications_dir(), "palemu.{}.{}.desktop".format(iid, pkg))
    for f in (p, os.path.join(icons_dir(iid), pkg + ".png")):
        try:
            os.unlink(f)
        except FileNotFoundError:
            pass
