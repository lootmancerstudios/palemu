# SPDX-License-Identifier: GPL-3.0-or-later
"""Small root-side helpers: running commands, mounts, attaching to containers."""
import ctypes
import ctypes.util
import errno
import glob
import hashlib
import http.client
import logging
import os
import shutil
import socket
import stat
import subprocess
import time
import urllib.request
from typing import BinaryIO, Optional

from .. import paths, stock

log = logging.getLogger("palemu")

MS_BIND = 4096
MS_NOSUID = 2
MS_NODEV = 4
MS_REMOUNT = 32
MNT_DETACH = 2
_libc = ctypes.CDLL(ctypes.util.find_library("c") or "libc.so.6", use_errno=True)


class CommandError(RuntimeError):
    pass


def run(cmd: list, check: bool = True, env: Optional[dict] = None, input: Optional[str] = None,
        timeout: float = 300) -> subprocess.CompletedProcess:
    """Run a command, capture output, log it. Returns CompletedProcess."""
    log.debug("run: %s", " ".join(cmd))
    full_env = None
    if env:
        full_env = dict(os.environ)
        full_env.update(env)
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, env=full_env, input=input,
                           timeout=timeout, stdin=None if input is not None else subprocess.DEVNULL)
    except subprocess.TimeoutExpired as e:
        raise CommandError("{} timed out".format(cmd[0])) from e
    if r.stdout.strip():
        log.debug("  out: %s", r.stdout.strip()[-2000:])
    if r.stderr.strip():
        log.debug("  err: %s", r.stderr.strip()[-2000:])
    if check and r.returncode != 0:
        raise CommandError("{} failed ({}): {}".format(" ".join(cmd[:3]), r.returncode,
                                                     (r.stderr or r.stdout).strip()[-500:]))
    return r


def download(url: str, sha256: str, dest: str, what: str, attempts: int = 5) -> str:
    """Fetch url to dest unless dest already has the expected sha256; returns dest. An
    interrupted download resumes (also on the next call) from a part file named by the hash:
    one of another build is dropped, never extended.
    Callers serialize calls for the same dest (they share its part files)."""
    if os.path.isfile(dest) and sha256_file(dest) == sha256:
        return dest
    log.info("downloading %s", what)
    part = "{}.{}.part".format(dest, sha256[:16])
    for old in glob.glob(glob.escape(dest) + ".*.part"):
        if old != part:
            os.unlink(old)
    if os.path.isfile(part) and sha256_file(part) == sha256:
        attempts = 0          # finished before (a range past the end would fail)
    for attempt in range(attempts):
        have = os.path.getsize(part) if os.path.exists(part) else 0
        req = urllib.request.Request(mirror(url), headers={"Range": "bytes={}-".format(have)} if have else {})
        try:
            with urllib.request.urlopen(req, timeout=60) as r, open(part, "ab" if r.status == 206 else "wb") as f:
                shutil.copyfileobj(r, f, 1 << 20)
                # a server closing the connection early ends the copy as if it were complete
                size = r.headers.get("Content-Range", "").rpartition("/")[2] if r.status == 206 \
                    else r.headers.get("Content-Length") or ""
                if size.isdigit() and f.tell() < int(size):
                    raise OSError("the connection closed at {} of {} bytes".format(f.tell(), size))
            break
        except (OSError, http.client.HTTPException) as e:   # IncompleteRead: a chunked transfer cut short
            if attempt == attempts - 1:
                raise CommandError("cannot download {}: {}".format(what, e))
            log.info("download of %s interrupted (%s); resuming", what, e)
    if sha256_file(part) != sha256:
        os.unlink(part)
        raise CommandError("the downloaded {} does not match the expected checksum".format(what))
    os.replace(part, dest)
    return dest


def mirror(url: str) -> str:
    """SourceForge's automatic mirrors can crawl at ~100 KB/s: use its master server."""
    prefix = "https://sourceforge.net/projects/"
    if url.startswith(prefix) and "/files/" in url:
        project, _, path = url[len(prefix):].partition("/files/")
        return "https://master.dl.sourceforge.net/project/{}/{}".format(project, path.rsplit("/download", 1)[0])
    return url


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def read_text(path: str) -> str:
    with open(path) as f:
        return f.read()


def bind_mount(src: str, dst: str) -> None:
    if _libc.mount(src.encode(), dst.encode(), None, MS_BIND, None) != 0:
        e = ctypes.get_errno()
        raise OSError(e, "bind mount {} -> {} failed: {}".format(src, dst, os.strerror(e)))


def guard_mount(path: str) -> None:
    """Bind path onto itself and make that mount nosuid,nodev. For trees Android writes as root
    that the host user can also reach: a setuid binary or device node planted there must not
    work from the host. Bind mounts copy their source's flags, so the container's own bind of
    path is nosuid,nodev too (as Android mounts /data itself). Idempotent."""
    if not is_mount(path):
        bind_mount(path, path)
    flags = MS_REMOUNT | MS_BIND | MS_NOSUID | MS_NODEV
    if _libc.mount(None, path.encode(), None, flags, None) != 0:
        e = ctypes.get_errno()
        raise OSError(e, "remount {} nosuid,nodev failed: {}".format(path, os.strerror(e)))


def umount(path: str, lazy: bool = False) -> None:
    if _libc.umount2(path.encode(), MNT_DETACH if lazy else 0) != 0:
        e = ctypes.get_errno()
        raise OSError(e, "umount {} failed: {}".format(path, os.strerror(e)))


def mounts_under(path: str) -> list:
    """Mount points equal to or below path (deepest first)."""
    path = os.path.realpath(path)
    found = []
    with open("/proc/self/mountinfo") as f:
        for line in f:
            mp = line.split()[4].replace("\\040", " ")
            if mp == path or mp.startswith(path + "/"):
                found.append(mp)
    return sorted(set(found), key=lambda p: p.count("/"), reverse=True)


def is_mount(path: str) -> bool:
    return os.path.realpath(path) in mounts_under(path)


def umount_tree(path: str) -> None:
    """Unmount everything at or below path (trailing-slash safe, unlike stock)."""
    for _ in range(3):
        mps = mounts_under(path)
        if not mps:
            return
        for mp in mps:
            try:
                umount(mp)
            except OSError as e:
                log.debug("umount %s: %s", mp, e)
    for mp in mounts_under(path):
        log.warning("lazy-unmounting busy mount %s", mp)
        try:
            umount(mp, lazy=True)
        except OSError:
            pass


# Our own mount helpers. Stock tools.helpers.mount runs commands through
# run_core.foreground_pipe, which leaks a pipe and an epoll fd per call.

def mount_image(image: str, target: str) -> None:
    """Mount an Android image read-only."""
    os.makedirs(target, exist_ok=True)
    run(["mount", "-o", "ro", image, target])
    if not is_mount(target):
        raise RuntimeError("mount failed: {} -> {}".format(image, target))


def overlay_opts(lowers: list, upper: str, work: str, writable: bool) -> str:
    if writable:
        return ",".join(["lowerdir=" + ":".join(lowers), "upperdir=" + upper, "workdir=" + work, "xino=off"])
    # The upper layer becomes the top read-only lower: earlier changes stay visible, nothing new is written.
    return "ro,lowerdir=" + ":".join([upper] + list(lowers)) + ",xino=off"


def mount_overlay(lowers: list, target: str, upper: str, work: str, writable: bool = False) -> None:
    for d in (upper, work):
        os.makedirs(d, exist_ok=True)
    run(["mount", "-t", "overlay", "-o", overlay_opts(lowers, upper, work, writable), "overlay", target])


def bind(src: str, dst: str) -> None:
    """Bind a directory, once."""
    if is_mount(dst):
        return
    os.makedirs(dst, exist_ok=True)
    bind_mount(src, dst)


def bind_file(src: str, dst: str) -> None:
    """Bind a file, once; dst is made if it is missing."""
    if is_mount(dst):
        return
    if not os.path.exists(dst):
        with open(dst, "a"):
            pass
    bind_mount(src, dst)


def apparmor_profile_loaded(name: str) -> bool:
    try:
        with open("/sys/kernel/security/apparmor/profiles") as f:
            return any(line.split(" ")[0] == name for line in f)
    except OSError:
        return False


def _open_user_path(src_path: str, uid: int, flags: int, is_kind, kind: str) -> int:
    """O_PATH fd of a user's src_path: a real (non-symlink) kind owned by uid, under
    /run/user/<uid>. Binding it through /proc/self/fd mounts exactly the checked inode."""
    # shortcut: only logind's (or elogind's) runtime dirs are trusted; widen this check if a host
    # without a logind (XDG_RUNTIME_DIR elsewhere) is to be supported
    runtime = "/run/user/{}/".format(uid)
    norm = os.path.normpath(src_path)
    if not norm.startswith(runtime):
        raise PermissionError("{} {} is not under {}".format(kind, src_path, runtime))
    fd = os.open(norm, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC | flags)
    st = os.fstat(fd)
    if not is_kind(st.st_mode) or st.st_uid != uid:
        os.close(fd)
        raise PermissionError("{} is not a {} owned by uid {}".format(src_path, kind, uid))
    return fd


def stage_socket(src_path: str, dst_path: str, uid: int) -> None:
    """Validate a user's socket and bind it at a root-owned path."""
    fd = _open_user_path(src_path, uid, 0, stat.S_ISSOCK, "socket")
    try:
        os.makedirs(os.path.dirname(dst_path), mode=0o700, exist_ok=True)
        if is_mount(dst_path):
            umount_tree(dst_path)
        if not os.path.exists(dst_path):
            with open(dst_path, "w"):
                pass
        bind_mount("/proc/self/fd/{}".format(fd), dst_path)
    finally:
        os.close(fd)


def stage_dir(src_path: str, dst_path: str, uid: int) -> None:
    """Validate a user's directory and bind it at a root-owned path. A socket made anew in it
    (a restarted renderer) shows up there too, which a bind of the socket itself would miss."""
    fd = _open_user_path(src_path, uid, os.O_DIRECTORY, stat.S_ISDIR, "directory")
    try:
        if is_mount(dst_path):
            umount_tree(dst_path)
        os.makedirs(dst_path, mode=0o700, exist_ok=True)
        bind_mount("/proc/self/fd/{}".format(fd), dst_path)
    finally:
        os.close(fd)


def chown_tree_top(path: str, uid: int, gid: int, mode: int) -> None:
    """Make a directory (and its parents) and give it its owner and mode."""
    os.makedirs(path, exist_ok=True)
    os.chown(path, uid, gid)
    os.chmod(path, mode)


def open_in_container(pid: int, rel: str, flags: int, mode: int = 0o600) -> int:
    """Open rel inside a running container's root without following symlinks:
    an absolute link planted inside would otherwise resolve against the host."""
    return open_beneath("/proc/{}/root".format(int(pid)), rel, flags, mode)


def beneath(root: str, rel: str, create_dir: bool = True) -> str:
    """root/rel, checked to contain no symlink below root: each component must be a real
    directory (made if missing and create_dir) or, for the last, a real non-directory file.
    For mount targets in a rootfs whose overlays Android writes: a planted /vendor -> /etc
    would otherwise make the daemon mount over host files. Run while the container is
    stopped, so nothing can swap a component between this check and the mount."""
    parts = [p for p in rel.split("/") if p]
    if any(p in (".", "..") for p in parts):
        raise PermissionError("refusing {}/{}: '.' or '..' in the path".format(root, rel))
    fd = os.open(root, os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for i, part in enumerate(parts):
            last = i == len(parts) - 1
            try:
                st = os.stat(part, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                if not create_dir:
                    if last:
                        break
                    raise
                os.mkdir(part, 0o755, dir_fd=fd)
                st = os.stat(part, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISLNK(st.st_mode):
                raise PermissionError("refusing {}/{}: {} is a symlink".format(root, rel, "/".join(parts[:i + 1])))
            if last and not stat.S_ISDIR(st.st_mode):
                break
            nfd = os.open(part, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
            os.close(fd)
            fd = nfd
    finally:
        os.close(fd)
    return os.path.join(root, *parts)


def open_beneath(root: str, rel: str, flags: int, mode: int = 0o600) -> int:
    """Open root/rel without following a symlink in rel: its components are written by
    Android or by the instance's owner, either of whom could point them at host files."""
    fd = os.open(root, os.O_PATH | os.O_DIRECTORY)
    try:
        parts = rel.split("/")
        for part in parts[:-1]:
            nfd = os.open(part, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = nfd
        return os.open(parts[-1], flags | os.O_NOFOLLOW, mode, dir_fd=fd)
    finally:
        os.close(fd)


def open_file_beneath(root: str, rel: str) -> BinaryIO:
    """root/rel open for reading, found as open_beneath finds it, and only if it is a regular
    file. It is looked at before it is opened: opening a FIFO waits for a writer and opening
    some devices does something. FileNotFoundError if there is none, OSError (ELOOP) if it is a
    link, ValueError if it is anything else."""
    fd = open_beneath(root, rel, os.O_PATH | os.O_CLOEXEC)
    try:
        mode = os.fstat(fd).st_mode
        if stat.S_ISLNK(mode):
            raise OSError(errno.ELOOP, "a link", rel)
        if not stat.S_ISREG(mode):
            raise ValueError("{} is not a regular file".format(os.path.basename(rel)))
        # the file just looked at, whatever its path leads to by now
        return os.fdopen(os.open("/proc/self/fd/{}".format(fd), os.O_RDONLY | os.O_CLOEXEC), "rb")
    finally:
        os.close(fd)


# -- LXC ---------------------------------------------------------------------

def active_ids() -> set:
    """Ids of the instances whose container isn't stopped (one lxc-ls for all)."""
    r = run(["lxc-ls", "-P", paths.LXC_PATH, "--active", "-1"], check=False)
    return {n[len(paths.container_name("")):] for n in r.stdout.split()
            if n.startswith(paths.container_name(""))}


def adb_disconnect(serial: str) -> None:
    """Drop an `adb connect` device from the local adb server while adbd still answers. Once the
    container is gone, adb keeps it in its reconnect loop as offline and ignores `adb disconnect`."""
    cmd = "host:disconnect:" + serial
    try:
        # ponytail: the default server port; a user's ANDROID_ADB_SERVER_PORT isn't seen here
        with socket.create_connection(("127.0.0.1", 5037), timeout=2) as s:
            s.sendall(b"%04x%s" % (len(cmd), cmd.encode()))
            s.recv(4)   # OKAY once the device is dropped
    except OSError:
        pass        # no adb server running


def container_pid(iid: str) -> Optional[int]:
    """The container's init pid, or None when it isn't running."""
    r = run(["lxc-info", "-P", paths.LXC_PATH, "-n", paths.container_name(iid), "-pH"], check=False)
    pid = r.stdout.strip()
    return int(pid) if pid.isdigit() else None


LXC_STATES = ("RUNNING", "FROZEN", "STOPPED", "STARTING", "STOPPING", "FREEZING", "ABORTING")


def lxc_state(iid: str) -> str:
    """The container's state, or UNKNOWN when lxc-info can't tell (it failed to run, under memory
    pressure say). Never STOPPED on a guess: callers clean up and stop a STOPPED instance, and
    would take a running one down with it."""
    name = paths.container_name(iid)
    for attempt in range(2):
        try:
            r = run(["lxc-info", "-P", paths.LXC_PATH, "-n", name, "-sH"], check=False)
        except OSError:
            r = None
        s = r.stdout.strip() if r is not None else ""
        if s in LXC_STATES:
            return s
        if r is not None and not os.path.exists(os.path.join(paths.LXC_PATH, name, "config")):
            return "STOPPED"            # never started: there's no container to ask about
        if not attempt:
            time.sleep(0.2)
    return "UNKNOWN"


_classpath_cache = {}   # id -> (its container's cgroup inode, new at each start; classpath variables)


def android_attach_env(iid: str) -> dict:
    """The environment Android's own shell has, for commands run in it: stock's, with the
    classpaths Android writes at boot (pm and am need them)."""
    env = stock.android_env()
    try:
        ino = os.stat("/sys/fs/cgroup/lxc.payload." + paths.container_name(iid)).st_ino
    except OSError:
        ino = None
    cached = _classpath_cache.get(iid)
    if ino and cached and cached[0] == ino:     # saves an lxc-attach on every attach()
        env.update(cached[1])
        return env
    r = run(["lxc-attach", "-P", paths.LXC_PATH, "-n", paths.container_name(iid), "--clear-env",
             "--", "/system/bin/cat", "/data/system/environ/classpath"], check=False)
    found = {}
    for line in r.stdout.splitlines():
        parts = line.split(" ", 2)
        if len(parts) == 3 and any(p in parts[1] for p in ("CLASSPATH", "SYSTEMSERVER")):
            found[parts[1]] = parts[2]
    if ino and found:       # early in boot Android hasn't written it yet
        _classpath_cache[iid] = (ino, found)
    env.update(found)
    return env


def attach(iid: str, argv: list, check: bool = True, timeout: float = 300,
           env: Optional[dict] = None) -> subprocess.CompletedProcess:
    """Run argv inside the container as root with the Android environment."""
    env = env or android_attach_env(iid)
    cmd = ["lxc-attach", "-P", paths.LXC_PATH, "-n", paths.container_name(iid), "--clear-env"]
    for k, v in env.items():
        cmd += ["--set-var", "{}={}".format(k, v)]
    cmd += ["--"] + list(argv)
    # Output goes through pipes: lxc-attach chmods its stdout otherwise
    return run(cmd, check=check, timeout=timeout)
