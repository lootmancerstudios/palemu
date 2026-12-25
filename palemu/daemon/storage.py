# SPDX-License-Identifier: GPL-3.0-or-later
"""Instances' Android data (root): stock Waydroid's, copies for clones, new identities, deletes.

Android's /data belongs to raw Android uids and is written from inside the container, so nothing in
it is trusted: no link is followed out of it, no file is read without a bound, and copies keep it
guarded from the host (util.guard_mount).
"""
import contextlib
import fcntl
import os
import pwd
import secrets
import shutil
import sqlite3
import stat
import tempfile

from .. import paths
from ..files import write_atomic
from ..instance import Instance
from .util import attach, is_mount, log, open_file_beneath, run, umount_tree

SSAID_FILES = ("system/users/0/settings_ssaid.xml", "system/users/0/settings_ssaid.xml.fallback")
# A clone made for another account starts signed out: Android's account databases (the Google
# account and its long-lived token) go before its first boot, and Google's apps' own data after.
# A token used from two devices at once looks stolen to Google.
ACCOUNT_FILES = tuple("{}/0/{}{}".format(d, db, suffix)
                      for d, db in (("system_ce", "accounts_ce.db"), ("system_de", "accounts_de.db"))
                      for suffix in ("", "-journal", "-wal", "-shm"))
GMS_PACKAGES = ("com.google.android.gsf", "com.google.android.gms", "com.android.vending")


STOCK_DATA = ".local/share/waydroid/data"     # in the user's home
AID_SYSTEM = 1000
COPY_TIMEOUT_S = 3600       # rm -rf of a full /data


def stock_data_path(uid: int) -> str:
    return os.path.join(pwd.getpwuid(uid).pw_dir, STOCK_DATA)


def open_stock_data(uid: int) -> int:
    """O_PATH fd of the user's stock Waydroid data dir (raises OSError if missing).

    The user controls everything below their home: open each step without
    following symlinks and use the fd, so nothing can be swapped in between."""
    fd = os.open(os.path.realpath(pwd.getpwuid(uid).pw_dir), os.O_PATH | os.O_DIRECTORY)
    try:
        for part in STOCK_DATA.split("/"):
            nfd = os.open(part, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = nfd
        # Android's init chowns /data, this directory, to its system uid at every boot
        if os.fstat(fd).st_uid not in (uid, AID_SYSTEM):
            raise OSError("{} is not owned by uid {}".format(stock_data_path(uid), uid))
    except OSError:
        os.close(fd)
        raise
    return fd


def copy_data(src: str, dst: str) -> None:
    """Copy an Android /data tree preserving ownership, modes and xattrs.
    src may be a /proc/<pid>/fd/<n> path: its contents are copied into dst. A dst that is a
    mount point (a data dir already guarded nosuid,nodev, see util.guard_mount) is copied
    into as it is, so nothing copied is ever usable from the host unguarded; it must be empty.
    Any other dst is replaced by a new root-only directory (cp -a then gives it src's mode)."""
    # is_mount, not os.path.ismount: a directory bound onto itself has its parent's device
    if is_mount(dst):
        if os.listdir(dst):
            raise RuntimeError("{} is not empty".format(dst))
    else:
        if os.path.lexists(dst):
            shutil.rmtree(dst)
        os.makedirs(dst, mode=0o700)
    copy_tree(src, dst)
    if not stat.S_ISDIR(os.lstat(dst).st_mode):
        raise RuntimeError("copy produced no data directory")


FICLONE = 0x40049409            # the ioctl that makes one file share another's blocks


def shares_blocks(src: str, dst: str) -> bool:
    """Whether a copy from src into directory dst takes no space of its own: the same filesystem,
    one that can share blocks between files (btrfs, XFS)."""
    try:
        if os.stat(src).st_dev != os.stat(dst).st_dev:
            return False
        with tempfile.TemporaryFile(dir=dst) as a, tempfile.TemporaryFile(dir=dst) as b:
            a.write(b"\0" * 4096)
            a.flush()
            fcntl.ioctl(b.fileno(), FICLONE, a.fileno())
            return True
    except OSError:
        return False


def tree_size(top: str) -> int:
    """The space src's files take on the disk, hard links counted once. Links are never followed;
    only sizes are read, so a tree changed meanwhile can at most make it wrong."""
    total, seen = 0, set()
    for d, _dirs, names in os.walk(top):
        for n in names:
            try:
                st = os.lstat(os.path.join(d, n))
            except OSError:
                continue
            if st.st_nlink > 1:
                if (st.st_dev, st.st_ino) in seen:
                    continue
                seen.add((st.st_dev, st.st_ino))
            total += st.st_blocks * 512
    return total


# -- copying a tree the user can change while it is copied ----------------------------------------

DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
COPY_MAX_DEPTH = 256
COPY_XATTRS = ("user.", "security.selinux")     # as a device file keeps: never file capabilities


def copy_tree(src: str, dst: str) -> None:
    """src's contents into the directory dst, as root, keeping owners, modes, times, the
    extended attributes Android uses and hard links; setuid and setgid bits dropped; sockets and
    the like (a stopped device's live state) left out. The owner can change src while it is
    copied (cp -a would follow a directory swapped for a link to anywhere on the host): each
    directory and file is opened from its parent's open directory, never through a link. src may
    be a /proc/<pid>/fd/<n> path (an fd opened safely beforehand). Same-filesystem copies share
    their data where the filesystem can (copy_file_range)."""
    sfd = os.open(src, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | (0 if src.startswith("/proc/") else os.O_NOFOLLOW))
    try:
        dfd = os.open(dst, DIR_FLAGS)
        try:
            _copy_dir(sfd, dfd, dfd, "", {}, 0)
            _copy_meta(sfd, dfd, os.fstat(sfd))
        finally:
            os.close(dfd)
    finally:
        os.close(sfd)


def _copy_dir(sfd: int, dfd: int, droot: int, rel: str, seen: dict, depth: int) -> None:
    if depth >= COPY_MAX_DEPTH:
        return
    for name in sorted(os.listdir(sfd)):
        here = os.path.join(rel, name)
        try:
            st = os.stat(name, dir_fd=sfd, follow_symlinks=False)
        except FileNotFoundError:
            continue
        if stat.S_ISDIR(st.st_mode):
            try:
                csfd = os.open(name, DIR_FLAGS, dir_fd=sfd)
            except OSError:
                continue                # gone, or swapped for a link since it was looked at
            try:
                os.mkdir(name, 0o700, dir_fd=dfd)
                cdfd = os.open(name, DIR_FLAGS, dir_fd=dfd)
                try:
                    _copy_dir(csfd, cdfd, droot, here, seen, depth + 1)
                    _copy_meta(csfd, cdfd, os.fstat(csfd))
                finally:
                    os.close(cdfd)
            finally:
                os.close(csfd)
        elif stat.S_ISREG(st.st_mode):
            key = (st.st_dev, st.st_ino)
            if st.st_nlink > 1 and key in seen:
                os.link(seen[key], here, src_dir_fd=droot, dst_dir_fd=droot, follow_symlinks=False)
                continue
            try:
                ifd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=sfd)
            except OSError:
                continue                # gone, or swapped for a link (ELOOP) since it was looked at
            try:
                ist = os.fstat(ifd)
                if not stat.S_ISREG(ist.st_mode):
                    continue
                ofd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600,
                              dir_fd=dfd)
                try:
                    _copy_data(ifd, ofd, ist.st_size)
                    _copy_meta(ifd, ofd, ist)
                finally:
                    os.close(ofd)
            finally:
                os.close(ifd)
            if st.st_nlink > 1:
                seen[key] = here
        elif stat.S_ISLNK(st.st_mode):
            try:
                target = os.readlink(name, dir_fd=sfd)
            except OSError:
                continue
            os.symlink(target, name, dir_fd=dfd)
            os.chown(name, st.st_uid, st.st_gid, dir_fd=dfd, follow_symlinks=False)
            os.utime(name, ns=(st.st_atime_ns, st.st_mtime_ns), dir_fd=dfd, follow_symlinks=False)


def _copy_data(ifd: int, ofd: int, size: int) -> None:
    left = size
    try:
        while left > 0:
            n = os.copy_file_range(ifd, ofd, min(left, 1 << 30))
            if n == 0:
                return
            left -= n
        return
    except OSError:
        if left != size:
            raise
    while True:                         # a filesystem copy_file_range can't do: read and write
        chunk = os.read(ifd, 1 << 20)
        if not chunk:
            return
        os.write(ofd, chunk)


def _copy_meta(ifd: int, ofd: int, st: os.stat_result) -> None:
    """src's owner, kept extended attributes, mode (no setuid or setgid) and times onto ofd."""
    os.fchown(ofd, st.st_uid, st.st_gid)
    try:
        names = os.listxattr(ifd)
    except OSError:
        names = []
    for n in names:
        if n.startswith(COPY_XATTRS):
            try:
                os.setxattr(ofd, n, os.getxattr(ifd, n))
            except OSError:
                pass
    os.fchmod(ofd, stat.S_IMODE(st.st_mode) & 0o1777)
    os.utime(ofd, ns=(st.st_atime_ns, st.st_mtime_ns))


def reset_ids_offline(data_dir: str) -> None:
    """Before first boot: drop the SSAID store so Android regenerates the per-app Android ID key,
    and the account databases so the clone is signed out. (Settings files are binary XML; never
    edit them.)"""
    root = os.path.realpath(data_dir)
    for rel in SSAID_FILES + ACCOUNT_FILES:
        p = os.path.join(data_dir, rel)
        # never follow a symlinked parent out of the data tree
        if os.path.realpath(os.path.dirname(p)).startswith(root + os.sep) and os.path.lexists(p):
            os.unlink(p)


SHADER_CACHES = ("com.android.skia.shaders_cache", "com.android.opengl.shaders_cache")


def clear_shader_caches(data_dir: str) -> None:
    """Delete the apps' GPU shader caches (hwui's and EGL's, in each app's code_cache): they
    hold what the renderer of the last start built, and Android 13's hwui divides by zero
    cleaning one another renderer filled (the launcher crashed in a loop after a move from
    software to NVIDIA). Android's tree: no symlink is followed."""
    def subdirs(fd, names=None):
        for name in names or os.listdir(fd):
            try:
                sub = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
            except OSError:
                continue                    # missing, a file or a symlink
            try:
                yield sub
            finally:
                os.close(sub)

    def clear_apps(fd):
        for app in subdirs(fd):
            for cache in subdirs(app, ["code_cache"]):
                for name in SHADER_CACHES:
                    try:
                        os.unlink(name, dir_fd=cache)
                    except OSError:
                        pass

    root = os.open(data_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for apps in subdirs(root, ["data"]):             # data/<app>: user 0
            clear_apps(apps)
        for top in subdirs(root, ["user", "user_de"]):   # user[_de]/<user>/<app> (user/0 links to data)
            for user in subdirs(top):
                clear_apps(user)
    finally:
        os.close(root)


def reset_ids_online(iid: str) -> list:
    """After boot: new legacy android_id and fresh Google Services identity."""
    out = []
    new_id = secrets.token_hex(8)
    # must work: a reset marked done that never ran leaves a clone with its source's identity
    attach(iid, ["/system/bin/settings", "put", "secure", "android_id", new_id])
    out.append("android_id={}".format(new_id))
    pkgs = attach(iid, ["/system/bin/pm", "list", "packages"], check=False).stdout
    for pkg in GMS_PACKAGES:
        if "package:" + pkg + "\n" in pkgs + "\n":
            r = attach(iid, ["/system/bin/pm", "clear", pkg], check=False)
            if "Success" not in r.stdout:
                # left pending: the next boot tries again rather than keep the source's identity
                raise RuntimeError("pm clear {}: {}".format(pkg, (r.stdout + r.stderr).strip()[-200:]))
            out.append("cleared " + pkg)
    return out


GSF_DB = "data/com.google.android.gsf/databases/gservices.db"
GSF_DB_MAX = 64 * 1024 ** 2
COPY_CHUNK = 1 << 20


def gsf_id(inst: Instance) -> str:
    """The Google Services Framework ID (decimal) used for device registration, or ''.
    Read from GSF's database: Android's own provider query answers nothing on 14 and newer.
    The database and its write-ahead log (GMS keeps recent rows there) are read from a private
    copy: Android's files are only ever read, and a FIFO or a huge file planted there is refused."""
    with tempfile.TemporaryDirectory() as tmp:
        for suffix in ("", "-wal"):
            try:
                src = open_file_beneath(inst.data_dir, GSF_DB + suffix)
            except OSError:
                if suffix:
                    continue        # no log: everything is in the database
                return ""
            except ValueError:      # not a regular file
                return ""
            with src:
                st = os.fstat(src.fileno())
                if st.st_size > GSF_DB_MAX:
                    return ""
                with open(os.path.join(tmp, "gservices.db" + suffix), "wb") as out:
                    # at most the size checked: Android (or the owner) may grow the file meanwhile
                    left = st.st_size
                    while left > 0:
                        chunk = src.read(min(left, COPY_CHUNK))
                        if not chunk:
                            break
                        out.write(chunk)
                        left -= len(chunk)
        try:
            db = sqlite3.connect(os.path.join(tmp, "gservices.db"))
            try:
                row = db.execute("SELECT value FROM main WHERE name = 'android_id'").fetchone()
            finally:
                db.close()
        except sqlite3.Error:
            return ""
    return row[0] if row and str(row[0]).isdigit() else ""


DELETE_MARK = ".deleting"


def delete_mark(iid: str) -> str:
    """A file beside a device's directory while the device is being removed. If that is cut short
    (a power cut), the daemon's next start finishes it, whichever files went first."""
    return paths.instance_dir(iid) + DELETE_MARK


def delete_instance_files(inst: Instance) -> None:
    """Everything of an instance on disk: its directory, its LXC config, its staged sockets."""
    umount_tree(inst.dir)
    umount_tree(paths.staging_dir(inst.id))
    mark = delete_mark(inst.id)
    try:
        write_atomic(mark, "", durable=True)
    except OSError as e:        # a full disk: deleting is what makes room
        log.warning("%s: can't note that it is being deleted: %s", inst.id, e)
    for p in (inst.lxc_dir, inst.dir, paths.staging_dir(inst.id)):
        if os.path.isdir(p):
            # cp/rm stay on this filesystem: never follow into a stray mount
            run(["rm", "-rf", "--one-file-system", p], timeout=COPY_TIMEOUT_S)
    with contextlib.suppress(FileNotFoundError):
        os.unlink(mark)
