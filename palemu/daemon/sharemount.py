# SPDX-License-Identifier: GPL-3.0-or-later
"""Puts a user's folder into a running device's storage, or takes it out (sharedfolder.py).

    python3 -m palemu.daemon.sharemount add PID OWNER_UID ANDROID_UID FOLDER [create]
    python3 -m palemu.daemon.sharemount remove PID

Run by the daemon (sharing.py) as root, as a process of its own: it enters the device's mount
namespace, which a process with threads can't. PID is the device's init.

Android reads its internal storage through its media provider, an app with a user id of its own,
and a file's owner there is that app. The container has no user namespace, so the folder is given
to Android as an id-mapped mount: its owner on the PC is shown to Android as the media provider
(ANDROID_UID), and what Android makes in it belongs to the owner on the PC. Nobody else's files
map at all. It is put where the media provider reads storage from, after Android has set its
storage up: Android binds that place without what is mounted in it, so a mount made before boot is
never seen. It exists in the device's mount namespace only; nothing is mounted on the PC, so
copying, exporting and deleting a device never meet the user's files.

The folder is opened as its owner, without following a link in its last part, and it is that
opened folder that is mounted, whatever its path points to afterwards.
"""
import ctypes
import errno
import os
import pwd
import stat
import struct
import sys

from .. import sharedfolder

LOWER = "/mnt/pass_through/0/emulated/0/" + sharedfolder.NAME    # where the media provider reads
DATA = "/data/media/0/" + sharedfolder.NAME                      # the same place, by its other path
MEDIA_RW = 1023                     # Android's group for the storage
SYS_OPEN_TREE, SYS_MOVE_MOUNT, SYS_MOUNT_SETATTR = 428, 429, 442     # the same on every architecture
OPEN_TREE_CLONE, AT_EMPTY_PATH = 0x1, 0x1000
MOVE_MOUNT_F_EMPTY_PATH, MOVE_MOUNT_T_EMPTY_PATH = 0x4, 0x40
MOUNT_ATTR_NOSUID, MOUNT_ATTR_NODEV, MOUNT_ATTR_NOEXEC, MOUNT_ATTR_IDMAP = 0x2, 0x4, 0x8, 0x100000
CLONE_NEWNS, CLONE_NEWUSER = 0x20000, 0x10000000
MNT_DETACH = 2
STALE_MAX = 32                      # mounts of ours taken off one place before giving up

libc = ctypes.CDLL(None, use_errno=True)


class ShareError(Exception):
    pass


def _check(result: int, what: str) -> int:
    if result < 0:
        e = ctypes.get_errno()
        raise OSError(e, "{}: {}".format(what, os.strerror(e)))
    return result


def open_as_owner(path: str, uid: int, create: bool) -> int:
    """An O_PATH fd of the folder, opened with its owner's rights only (and made, if create)."""
    user = pwd.getpwuid(uid)
    os.setgroups(os.getgrouplist(user.pw_name, user.pw_gid))
    os.setegid(user.pw_gid)
    os.seteuid(uid)
    try:
        if create:
            os.makedirs(path, mode=0o755, exist_ok=True)
        return os.open(path, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as e:
        raise ShareError("{} can't be opened: {}".format(path, e.strerror)) from None
    finally:
        os.seteuid(0)
        os.setegid(0)
        os.setgroups([])


def checked(fd: int, uid: int) -> os.stat_result:
    """The opened folder's stat, if it may be shared: a folder of the owner's, and its real path
    one that sharedfolder.refused lets through."""
    st = os.fstat(fd)
    real = os.readlink("/proc/self/fd/{}".format(fd))
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != uid:
        raise ShareError("{} isn't a folder of yours".format(real))
    why = sharedfolder.refused(real, pwd.getpwuid(uid).pw_dir)
    if why:
        raise ShareError(why)
    return st


def owner_as(st: os.stat_result, android_id: int) -> int:
    """An fd of a user namespace in which the folder's owner and group are android_id: the map
    of the id-mapped mount. (A process is needed to make one; it ends at once.)"""
    ready_r, ready_w = os.pipe()
    go_r, go_w = os.pipe()
    child = os.fork()
    if child == 0:
        ok = libc.unshare(CLONE_NEWUSER) == 0
        os.write(ready_w, b"1" if ok else b"0")
        os.read(go_r, 1)
        os._exit(0)
    try:
        if os.read(ready_r, 1) != b"1":
            raise ShareError("couldn't make a user namespace")
        with open("/proc/{}/uid_map".format(child), "w") as f:
            f.write("{} {} 1".format(st.st_uid, android_id))        # on the disk -> as Android sees it
        with open("/proc/{}/gid_map".format(child), "w") as f:
            f.write("{} {} 1".format(st.st_gid, android_id))
        return os.open("/proc/{}/ns/user".format(child), os.O_RDONLY | os.O_CLOEXEC)
    finally:
        os.write(go_w, b"1")
        os.waitpid(child, 0)
        for fd in (ready_r, ready_w, go_r, go_w):
            os.close(fd)


def mapped_clone(folder_fd: int, userns_fd: int) -> int:
    """A detached mount of the folder, id-mapped, from which nothing runs."""
    tree = _check(libc.syscall(SYS_OPEN_TREE, folder_fd, b"", OPEN_TREE_CLONE | AT_EMPTY_PATH | os.O_CLOEXEC),
                  "open_tree")
    attr = struct.pack("QQQQ", MOUNT_ATTR_IDMAP | MOUNT_ATTR_NOSUID | MOUNT_ATTR_NODEV | MOUNT_ATTR_NOEXEC,
                       0, 0, userns_fd)
    if libc.syscall(SYS_MOUNT_SETATTR, tree, b"", AT_EMPTY_PATH, attr, ctypes.c_size_t(len(attr))) < 0:
        e = ctypes.get_errno()
        if e in (errno.EINVAL, errno.EPERM, errno.EOPNOTSUPP):
            raise ShareError("this folder's filesystem can't be shared with Android (it has no id-mapped "
                             "mounts): pick a folder on an ordinary disk")
        raise OSError(e, "mount_setattr: " + os.strerror(e))
    return tree


def enter(pid: int) -> None:
    """Into the device's mount namespace: paths are Android's from here on."""
    try:
        fd = os.open("/proc/{}/ns/mnt".format(pid), os.O_RDONLY | os.O_CLOEXEC)
    except OSError:
        raise ShareError("the device isn't running") from None
    _check(libc.setns(fd, CLONE_NEWNS), "setns")
    os.close(fd)


def take_out() -> None:
    """Unmount what we mounted before, at both of its paths (one follows the other, but not when
    Android has set its storage up again since)."""
    for path in (LOWER, DATA):
        for _ in range(STALE_MAX):
            if libc.umount2(path.encode(), MNT_DETACH) != 0:
                break


def put_in(tree: int, android_id: int) -> None:
    try:
        os.mkdir(LOWER, 0o770)
        # through what was made: the media provider may swap the path for a link meanwhile
        made = os.open(LOWER, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            os.fchown(made, android_id, MEDIA_RW)
            os.fchmod(made, 0o2770)
        finally:
            os.close(made)
    except FileExistsError:
        pass
    except OSError as e:
        raise ShareError("Android's storage isn't ready ({})".format(e.strerror)) from None
    try:
        target = os.open(LOWER, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        raise ShareError("{} in Android's storage isn't a folder".format(sharedfolder.NAME)) from None
    _check(libc.syscall(SYS_MOVE_MOUNT, tree, b"", target, b"", MOVE_MOUNT_F_EMPTY_PATH | MOVE_MOUNT_T_EMPTY_PATH),
           "move_mount")


def add(pid: int, uid: int, android_id: int, path: str, create: bool) -> None:
    folder_fd = open_as_owner(path, uid, create)
    st = checked(folder_fd, uid)
    tree = mapped_clone(folder_fd, owner_as(st, android_id))
    enter(pid)
    take_out()
    put_in(tree, android_id)


def remove(pid: int) -> None:
    enter(pid)
    take_out()
    try:
        os.rmdir(LOWER)             # ours, and empty unless something was saved there meanwhile
    except OSError:
        pass


def main(argv: list) -> int:
    try:
        if argv[:1] == ["add"] and len(argv) in (5, 6):
            add(int(argv[1]), int(argv[2]), int(argv[3]), argv[4], argv[5:] == ["create"])
        elif argv[:1] == ["remove"] and len(argv) == 2:
            remove(int(argv[1]))
        else:
            print(__doc__.strip().split("\n\n")[1], file=sys.stderr)
            return 2
    except ShareError as e:
        print(e, file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError) as e:
        print("couldn't share the folder: {}".format(e), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
