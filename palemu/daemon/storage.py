# SPDX-License-Identifier: GPL-3.0-or-later
"""Instance data operations (root): clone, identity reset, delete, APK install."""
import os
import pwd
import secrets
import shutil
import sqlite3
import stat
import tempfile

from .. import paths
from .util import attach, is_mount, log, open_beneath, run, umount_tree

SSAID_FILES = ("system/users/0/settings_ssaid.xml", "system/users/0/settings_ssaid.xml.fallback")
# A clone made for another account starts signed out: Android's account databases (the Google
# account and its long-lived token) go before its first boot, and Google's apps' own data after.
# A token used from two devices at once looks stolen to Google.
ACCOUNT_FILES = tuple("{}/0/{}{}".format(d, db, suffix)
                      for d, db in (("system_ce", "accounts_ce.db"), ("system_de", "accounts_de.db"))
                      for suffix in ("", "-journal", "-wal", "-shm"))
GMS_PACKAGES = ("com.google.android.gsf", "com.google.android.gms", "com.android.vending")


STOCK_DATA = ".local/share/waydroid/data"
AID_SYSTEM = 1000


def stock_data_path(uid):
    return os.path.join(pwd.getpwuid(uid).pw_dir, STOCK_DATA)


def open_stock_data(uid):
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


def copy_data(src, dst):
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
    run(["cp", "-a", "--reflink=auto", src + "/.", dst + "/"], timeout=3600)
    if not stat.S_ISDIR(os.lstat(dst).st_mode):
        raise RuntimeError("copy produced no data directory")


def reset_ids_offline(data_dir):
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


def clear_shader_caches(data_dir):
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


def reset_ids_online(iid):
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


def gsf_id(inst):
    """The Google Services Framework ID (decimal) used for device registration, or ''.
    Read from GSF's database: Android's own provider query answers nothing on 14 and newer.
    The database and its write-ahead log (GMS keeps recent rows there) are read from a private
    copy: Android's files are only ever read, and a FIFO or a huge file planted there is refused."""
    with tempfile.TemporaryDirectory() as tmp:
        for suffix in ("", "-wal"):
            try:
                fd = open_beneath(inst.data_dir, GSF_DB + suffix, os.O_RDONLY | os.O_NONBLOCK)
            except OSError:
                if suffix:
                    continue        # no log: everything is in the database
                return ""
            with os.fdopen(fd, "rb") as src:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode) or st.st_size > GSF_DB_MAX:
                    return ""
                with open(os.path.join(tmp, "gservices.db" + suffix), "wb") as out:
                    # at most the size checked: Android (or the owner) may grow the file meanwhile
                    left = st.st_size
                    while left > 0:
                        chunk = src.read(min(left, 1 << 20))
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


def delete_instance_files(inst):
    umount_tree(inst.dir)
    umount_tree(paths.staging_dir(inst.id))
    for p in (inst.lxc_dir, inst.dir, paths.staging_dir(inst.id)):
        if os.path.isdir(p):
            # cp/rm stay on this filesystem: never follow into a stray mount
            run(["rm", "-rf", "--one-file-system", p], timeout=3600)


def install_apk(inst, fd, filename):
    """Stream an APK into 'pm install -S' over stdin, or the APKs of an XAPK into one install session.

    Nothing is staged in the instance's data dir: its top level belongs to the
    user, so a root write there could be redirected through a planted symlink.
    """
    src = os.fdopen(fd, "rb", closefd=True)
    try:
        if filename.lower().endswith(".xapk"):
            out = _install_xapk(inst, src)
        else:
            out = _pm(inst, ["install", "-r", "-S", str(os.fstat(src.fileno()).st_size)], src)
    finally:
        src.close()
    log.info("%s: install %r: %s", inst.id, filename, out)
    return out


XAPK_MAX = 8 << 30      # the APKs of one XAPK unpacked (its OBBs aren't installed)


def _install_xapk(inst, src):
    """An XAPK is a zip of the app's APKs (base and splits): each is streamed from it into
    one pm install session. OBB files some XAPKs carry are not copied."""
    import zipfile
    try:
        z = zipfile.ZipFile(src)
    except zipfile.BadZipFile:
        raise RuntimeError("install failed: not an XAPK file")
    with z:
        apks = [i for i in z.infolist() if "/" not in i.filename and i.filename.lower().endswith(".apk")]
        if not apks:
            raise RuntimeError("install failed: no APKs in this XAPK")
        if sum(i.file_size for i in apks) > XAPK_MAX:      # sizes the zip claims: a bomb's are huge
            raise RuntimeError("install failed: this XAPK's APKs are over {} GB".format(XAPK_MAX >> 30))
        out = _pm(inst, ["install-create", "-r", "-S", str(sum(i.file_size for i in apks))])
        session = out[out.find("[") + 1:out.find("]")]
        if not session.isdigit():
            raise RuntimeError("install failed: " + out[-500:])
        try:
            for n, i in enumerate(apks):
                with z.open(i) as member:  # names are the zip's: never handed to pm
                    _pm(inst, ["install-write", "-S", str(i.file_size), session, "{}.apk".format(n), "-"],
                        member)
            return _pm(inst, ["install-commit", session])
        except BaseException:
            _pm(inst, ["install-abandon", session], check=False)
            raise


PM_TIMEOUT = 900       # seconds a pm command may take, its APK's streaming included


def _pump(p, src, sinks, timeout):
    """Feed src (a file object, or None) into p's stdin and each of p's output pipes into its sink
    (a function taking bytes) until they close, then reap p. Past timeout, p is killed and our
    ends of the pipes are closed; 5 s after p exits too.

    One thread and select: lxc-attach hands its pipes straight to the command in the container
    (there's no tty), so killing it closes none of them, and a read or write blocked on a hung pm
    or screencap would outlive any kill (and hold the instance lock)."""
    import selectors
    import subprocess
    import time
    deadline = time.monotonic() + timeout
    sel = selectors.DefaultSelector()
    for f, sink in sinks.items():
        sel.register(f, selectors.EVENT_READ, sink)
    if src is not None:
        os.set_blocking(p.stdin.fileno(), False)
        sel.register(p.stdin, selectors.EVENT_WRITE)
    elif p.stdin:
        p.stdin.close()
    chunk = b""
    try:
        while sel.get_map():
            if p.poll() is not None:    # what it left holding our pipes (system_server) gets 5 s
                deadline = min(deadline, time.monotonic() + 5)
            left = deadline - time.monotonic()
            if left <= 0:
                p.kill()
                break
            for key, _ in sel.select(min(left, 1)):
                if key.fileobj is p.stdin:
                    chunk = chunk or memoryview(src.read(1024 * 1024))
                    try:
                        if chunk:
                            chunk = chunk[os.write(key.fd, chunk):]
                            continue
                    except BlockingIOError:
                        continue
                    except OSError:
                        pass    # pm exited early; its output says why
                else:
                    data = os.read(key.fd, 1024 * 1024)
                    if data:
                        key.data(data)
                        continue
                sel.unregister(key.fileobj)
                key.fileobj.close()
    except BaseException:
        p.kill()                # a source or write error: don't leave lxc-attach behind
        raise
    finally:
        sel.close()
        for f in (p.stdin, *sinks):
            if f:
                f.close()
        try:
            p.wait(max(deadline - time.monotonic(), 0))
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()


def _pm(inst, args, src=None, check=True):
    """Run 'pm ARGS' in the instance, src (a file object) on its stdin; returns its output."""
    import subprocess
    from .util import android_attach_env
    # lxc-attach chowns/chmods its stdio, so it must never get the caller's
    # file descriptor directly: feed the APK through a pipe instead.
    env = android_attach_env(inst.id)
    cmd = ["lxc-attach", "-P", paths.LXC_PATH, "-n", inst.container, "--clear-env"]
    for k, v in env.items():
        cmd += ["--set-var", "{}={}".format(k, v)]
    cmd += ["--", "/system/bin/pm"] + args
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    out, err = [], []
    _pump(p, src, {p.stdout: out.append, p.stderr: err.append}, PM_TIMEOUT)
    out = b"".join(out + err).decode("utf-8", "replace").strip()
    if check and (p.returncode != 0 or "Success" not in out):
        raise RuntimeError("install failed: " + out[-500:])
    return out


def screenshot(inst, fd):
    """Write a PNG of the Android screen to fd (never handed to lxc-attach itself)."""
    import subprocess
    out = os.fdopen(fd, "wb", closefd=True)
    try:
        cmd = ["lxc-attach", "-P", paths.LXC_PATH, "-n", inst.container, "--clear-env",
               "--set-var", "PATH=/system/bin:/system/xbin:/vendor/bin", "--",
               "/system/bin/screencap", "-p"]
        p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        size = 0

        def write(chunk):
            nonlocal size
            out.write(chunk)
            size += len(chunk)
        _pump(p, None, {p.stdout: write}, 60)   # a hung screencap (e.g. re-frozen) would block the read
        if p.returncode != 0 or size == 0:
            raise RuntimeError("screencap failed")
        return size
    finally:
        out.close()
