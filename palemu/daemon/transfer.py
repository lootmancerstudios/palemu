# SPDX-License-Identifier: GPL-3.0-or-later
"""A device as one file, to keep or to carry to another PC (palemu export / import).

The file is a PAX tar, compressed with zstd (gzip where there is no zstd):

    palemu-device.json        what the device is: its Android, name, settings, identity
    data/...                  its Android /data: apps, their data, accounts; owners, modes, xattrs
    share/wallpaper           its default wallpaper, if it has one
    user/controls/<pkg>.json  the user's game controls and macros for its apps, which the user's
    user/macros/<id>.macro    own process adds and takes back (the daemon only passes them through)

Android's system image isn't in it: a device names its Android version, and the importing PC
fetches that image if it lacks it. Nothing machine-bound is either: the device's number, MAC and
binder nodes come from the importing PC, its GPU and CPU pinning go back to automatic.

The daemon is root and the file comes from anywhere, so reading it trusts nothing: every member is
checked before anything is written (its kind, its path, every directory on its way), and the data
lands only inside the new device's own directory.
"""
import base64
import io
import json
import os
import shutil
import stat
import subprocess
import tarfile
import time
from typing import Callable, Optional

from .. import __version__, catalog
from ..schema import ADMIN_SETTINGS, SETTINGS, validate_prop, validate_setting
from .errors import Error

FORMAT = 1
MANIFEST = "palemu-device.json"
MANIFEST_MAX = 1 << 20
EXTRA_MAX = 4 << 20                     # one control profile or macro
EXTRAS_MAX = 64 << 20
XATTR_KEY = "PALEMU.xattr."             # PAX header: base64 of one extended attribute
XATTRS_KEPT = ("user.", "security.selinux")     # never file capabilities and the like
# Settings that belong to the PC, not the device: back to their defaults on import
HOST_SETTINGS = ("gpu", "cpuset")
# shared_folder: a path on the other PC; cast: the TVs of this PC's network
NOT_CARRIED = ("agent", "shared_folder", "cast") + tuple(ADMIN_SETTINGS)
ZSTD_MAGIC, GZIP_MAGIC = b"\x28\xb5\x2f\xfd", b"\x1f\x8b"
COPY_BUF = 1 << 20
MAX_ENTRIES = 4_000_000                 # a device's /data holds some hundreds of thousands
MAX_DEPTH = 256
TAIL_MAX = 1 << 20                      # after the archive's end: zeros up to a full block
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


class TransferError(Error):
    def __init__(self, msg: str, name: str = "InvalidArgs"):
        super().__init__(msg, name)


# -- what the device is -----------------------------------------------------------------------

def manifest_for(cfg_instance: dict, properties: dict, name: str, identity: str, data_bytes: int) -> dict:
    settings = {k: v for k, v in cfg_instance.items()
                if k in SETTINGS and k not in NOT_CARRIED and k not in HOST_SETTINGS and k != "name"}
    return {"format": FORMAT, "palemu": __version__, "android": cfg_instance.get("android", catalog.DEFAULT),
            "name": name, "exported": time.strftime("%Y-%m-%dT%H:%M:%S"), "identity": identity,
            "settings": settings, "properties": dict(properties), "sizes": {"data": data_bytes}}


def check_manifest(raw: bytes, trusted: bool) -> dict:
    """The manifest, read and checked: settings and properties as the importing user may set them."""
    try:
        m = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise TransferError("not a Palemu device file") from None
    if not isinstance(m, dict) or not isinstance(m.get("format"), int):
        raise TransferError("not a Palemu device file")
    if m["format"] > FORMAT:
        raise TransferError("this device was saved by a newer Palemu ({}): update Palemu here first".format(
            m.get("palemu", "?")), "TooNew")
    if m.get("android") not in catalog.VERSIONS:
        raise TransferError("the device runs Android {}, which this Palemu doesn't know: update Palemu here "
                            "first".format(m.get("android")), "TooNew")
    settings, props = m.get("settings") or {}, m.get("properties") or {}
    if not isinstance(settings, dict) or not isinstance(props, dict):
        raise TransferError("the device's settings are damaged")
    clean = {}
    for k, v in settings.items():
        if k in SETTINGS and k not in NOT_CARRIED and k not in HOST_SETTINGS and k not in ("name", "android"):
            try:
                clean[k] = validate_setting(k, str(v), trusted=trusted)
            except ValueError:
                continue                    # a value this PC can't take (more CPUs than it has): its default
    m["settings"] = clean
    m["properties"] = {}
    for k, v in props.items():
        try:
            m["properties"][str(k)] = validate_prop(str(k), str(v), trusted=trusted)
        except ValueError:
            continue
    name = m.get("name")
    try:
        m["name"] = validate_setting("name", str(name)) if name else ""
    except ValueError:
        m["name"] = ""
    ident = m.get("identity")
    m["identity"] = ident if isinstance(ident, str) and ident.isalnum() and len(ident) <= 64 else ""
    return m


# -- writing ----------------------------------------------------------------------------------

def _compressor(out_fd: int):
    """(stream to write the tar into, process or None) for out_fd."""
    if shutil.which("zstd"):
        p = subprocess.Popen(["zstd", "-T0", "-3", "-q", "-c"], stdin=subprocess.PIPE, stdout=out_fd)
        return p.stdin, p
    return os.fdopen(os.dup(out_fd), "wb"), None


def _xattrs(path) -> dict:
    """The kept extended attributes of an open fd, or of a path itself (never through a link)."""
    out = {}
    kw = {} if isinstance(path, int) else {"follow_symlinks": False}
    try:
        names = os.listxattr(path, **kw)
    except OSError:
        return out
    for n in names:
        if n.startswith(XATTRS_KEPT):
            try:
                out[XATTR_KEY + n] = base64.b64encode(os.getxattr(path, n, **kw)).decode()
            except OSError:
                pass
    return out


def write_archive(out_fd: int, manifest: dict, data_dir: str, wallpaper: Optional[str], extras_fd: Optional[int],
                  on_entry: Optional[Callable] = None) -> None:
    """The device's file into out_fd."""
    stream, proc = _compressor(out_fd)
    mode = "w|" if proc else "w|gz"
    try:
        with tarfile.open(fileobj=stream, mode=mode, format=tarfile.PAX_FORMAT) as tf:
            raw = json.dumps(manifest, indent=1).encode()
            info = tarfile.TarInfo(MANIFEST)
            info.size, info.mtime, info.mode = len(raw), int(time.time()), 0o644
            tf.addfile(info, io.BytesIO(raw))
            _add_tree(tf, data_dir, "data", on_entry)
            if wallpaper and os.path.isfile(wallpaper) and not os.path.islink(wallpaper):
                tf.add(wallpaper, "share/wallpaper", recursive=False)
            if extras_fd is not None:
                _add_extras(tf, extras_fd, installed_packages(data_dir))
    finally:
        stream.close()
        if proc:
            if proc.wait() != 0:
                raise TransferError("compressing the device failed", "Failed")


class _Opened:
    """An open fd as the file object tarfile.gettarinfo takes: what it describes is what was opened."""

    def __init__(self, fd: int, name: str):
        self.fd, self.name = fd, name

    def fileno(self) -> int:
        return self.fd


def _add_tree(tf: tarfile.TarFile, root: str, arc: str, on_entry: Optional[Callable]) -> None:
    """root's tree, depth first and never through a link; sockets and the like (live state of a
    stopped device) are left out. The owner can change the tree while it is read, so each
    directory and file is opened from its parent's open directory without following a link:
    a directory swapped for a link half-way is never followed out of the tree."""
    try:
        fd = os.open(root, DIR_FLAGS)
    except OSError:
        return
    _add_dir(tf, fd, arc, on_entry, 0)


def _add_dir(tf: tarfile.TarFile, fd: int, name: str, on_entry: Optional[Callable], depth: int) -> None:
    """The open directory fd as name, then what is in it; closes fd."""
    try:
        info = tf.gettarinfo(arcname=name, fileobj=_Opened(fd, name))
        info.pax_headers.update(_xattrs(fd))
        tf.addfile(info)
        if on_entry:
            on_entry()
        if depth >= MAX_DEPTH:
            return
        try:
            kids = sorted(os.listdir(fd))
        except OSError:
            return
        for k in kids:
            _add_entry(tf, fd, k, name + "/" + k, on_entry, depth)
    finally:
        os.close(fd)


def _add_entry(tf: tarfile.TarFile, parent: int, k: str, name: str, on_entry: Optional[Callable],
               depth: int) -> None:
    # /proc/self/fd/<parent> is the directory opened, not a path that could be swapped; k itself
    # is never followed (lstat, O_NOFOLLOW)
    here = "/proc/self/fd/{}/{}".format(parent, k)
    try:
        st = os.lstat(here)
    except OSError:
        return
    if stat.S_ISDIR(st.st_mode):
        try:
            child = os.open(k, DIR_FLAGS, dir_fd=parent)
        except OSError:
            return
        _add_dir(tf, child, name, on_entry, depth + 1)
        return
    if stat.S_ISREG(st.st_mode):
        try:
            ffd = os.open(k, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=parent)
        except OSError:
            return
        with os.fdopen(ffd, "rb") as f:
            info = tf.gettarinfo(arcname=name, fileobj=_Opened(ffd, name))
            if info is None or not (info.isreg() or info.islnk()):
                return
            info.pax_headers.update(_xattrs(ffd))
            tf.addfile(info, f if info.isreg() else None)
    elif stat.S_ISLNK(st.st_mode):
        try:
            info = tf.gettarinfo(here, name)
        except OSError:
            return
        if info is None or not info.issym():
            return
        info.pax_headers.update(_xattrs(here))
        tf.addfile(info)
    else:
        return                          # sockets and the like
    if on_entry:
        on_entry()


def installed_packages(data_dir: str) -> set:
    """The apps on the device: Android keeps each one's data in /data/data/<package>."""
    try:
        return set(os.listdir(os.path.join(data_dir, "data")))
    except OSError:
        return set()


def _wanted(name: str, data: bytes, packages: set) -> bool:
    """Controls for an app on the device (or the default ones); macros for one, or for any app."""
    from .. import macrostore
    kind, base = name.split("/")[1:]
    if kind == "controls":
        pkg = base[:-len(".json")]
        return pkg == "default" or pkg in packages
    try:
        m = macrostore.parse(data.decode("utf-8"))
    except (UnicodeDecodeError, macrostore.MacroError):
        return False
    return m.app is None or m.app in packages


def _add_extras(tf: tarfile.TarFile, extras_fd: int, packages: set) -> None:
    """The user's controls and macros for the device's apps, from the client: copied member by
    member, only the kinds and names a device file may hold."""
    with os.fdopen(os.dup(extras_fd), "rb") as f:
        try:
            src = tarfile.open(fileobj=f, mode="r:")
        except tarfile.TarError:
            raise TransferError("the controls and macros sent along are damaged") from None
        total = 0
        with src:
            for m in src:
                if not (m.isreg() and extra_name_ok(m.name) and m.size <= EXTRA_MAX):
                    continue
                total += m.size
                if total > EXTRAS_MAX:
                    break
                data = src.extractfile(m).read(EXTRA_MAX + 1)
                if not _wanted(m.name, data, packages):
                    continue
                info = tarfile.TarInfo(m.name)
                info.size, info.mode, info.mtime = len(data), 0o600, m.mtime
                tf.addfile(info, io.BytesIO(data))


def extra_name_ok(name: str) -> bool:
    from .. import controlmap, macrostore
    parts = name.split("/")
    if len(parts) != 3 or parts[0] != "user":
        return False
    if parts[1] == "controls" and parts[2].endswith(".json"):
        return controlmap.valid_name(parts[2][:-5])
    if parts[1] == "macros" and parts[2].endswith(macrostore.EXT):
        return bool(macrostore.ID_RE.fullmatch(parts[2][:-len(macrostore.EXT)]))
    return False


# -- reading ----------------------------------------------------------------------------------

class _Entry(tarfile.TarInfo):
    """tarfile ends quietly where the data does, even half-way through the archive: this notes
    whether the end came with the block of zeros that closes one."""

    @classmethod
    def fromtarfile(cls, tf):
        try:
            return super().fromtarfile(tf)
        except tarfile.EOFHeaderError:
            tf.closed_properly = True
            raise


class Reader:
    """A device file opened for reading: its manifest first, then its members, streamed."""

    def __init__(self, in_fd: int):
        head = os.pread(in_fd, 4, 0)
        os.lseek(in_fd, 0, os.SEEK_SET)
        self.proc = None
        if head.startswith(ZSTD_MAGIC):
            if not shutil.which("zstd"):
                raise TransferError("this device file is zstd-compressed: install zstd", "Failed")
            self.proc = subprocess.Popen(["zstd", "-dc", "-q"], stdin=in_fd, stdout=subprocess.PIPE)
            stream, mode = self.proc.stdout, "r|"
        elif head.startswith(GZIP_MAGIC):
            stream, mode = os.fdopen(os.dup(in_fd), "rb"), "r|gz"
        else:
            raise TransferError("not a Palemu device file")
        self.stream = stream
        try:
            self.tf = tarfile.open(fileobj=stream, mode=mode, tarinfo=_Entry)
            first = self.tf.next()
        except tarfile.TarError:
            self.close()
            raise TransferError("not a Palemu device file") from None
        if first is None or first.name != MANIFEST or not first.isreg() or first.size > MANIFEST_MAX:
            self.close()
            raise TransferError("not a Palemu device file")
        self.manifest_raw = self.tf.extractfile(first).read(MANIFEST_MAX)

    def members(self):
        try:
            while True:
                m = self.tf.next()
                if m is None:
                    break
                yield m
        except tarfile.TarError as e:
            raise TransferError("the device file is damaged ({})".format(e)) from None
        if not getattr(self.tf, "closed_properly", False):
            raise TransferError("the device file is damaged (its end is missing: copy or download it again)")
        if self.proc:
            # what fills up the last block; zstd then says whether all of it was sound
            rest = self.stream.read(TAIL_MAX + 1)
            if len(rest) > TAIL_MAX or self.proc.wait() != 0:
                raise TransferError("the device file is damaged (zstd can't read all of it)")

    def close(self) -> None:
        try:
            self.stream.close()
        finally:
            if self.proc:
                self.proc.kill()
                self.proc.wait()


class Extractor:
    """Writes a device file's members under a new device's directories, checking each first.

    Only files, directories, symbolic links and hard links (to files already written); no absolute
    paths or "..", and never through a link: no member's path may run through one the archive made
    (a path it made a link is never a directory to write into). Owners are kept by number, setuid
    and setgid bits dropped, and of extended attributes only user.* and security.selinux kept."""

    def __init__(self, data_dir: str, wallpaper: str, extras_out: Optional[tarfile.TarFile],
                 max_bytes: Optional[int] = None):
        self.data_dir, self.wallpaper, self.extras_out = data_dir, wallpaper, extras_out
        self.links = set()      # paths (relative to data/) the archive made symbolic links
        self.files = set()      # ... and regular files: what a hard link may point at
        self.dirs = []          # (path, mode, mtime): set once their contents are in
        self.extras_bytes = 0
        # what the archive may unpack to: a small file can hold a lot of nothing (zeros, sparse
        # files), and the disk it fills is often the system's
        self.max_bytes = max_bytes
        self.written = 0
        self.entries = 0

    def member(self, tf: tarfile.TarFile, m: tarfile.TarInfo) -> None:
        name = m.name
        if name.startswith("user/"):
            return self._extra(tf, m)
        if name == "share/wallpaper":
            return self._wallpaper(tf, m)
        if name != "data" and not name.startswith("data/"):
            raise TransferError("unexpected entry {!r} in the device file".format(name[:120]))
        rel = check_path(name[5:]) if name != "data" else ""
        self.entries += 1
        if self.entries > MAX_ENTRIES:
            raise TransferError("the device file holds too many files")
        self._check_on_the_way(rel)
        if not rel:
            if not m.isdir():
                raise TransferError("damaged device file: data isn't a directory")
            return                      # the device's own directory: its owner and mode are this PC's
        path = os.path.join(self.data_dir, rel)
        if m.isdir():
            # lstat: a link the archive made at this path is not a directory to give a mode to
            try:
                st = os.lstat(path)
            except FileNotFoundError:
                os.mkdir(path, 0o700)
            else:
                if not stat.S_ISDIR(st.st_mode) or rel in self.links:
                    raise TransferError("{!r} is both a directory and something else".format(rel[:120]))
            self._meta(path, m, is_dir=True)
            return
        if os.path.lexists(path):
            raise TransferError("{!r} appears twice in the device file".format(rel[:120]))
        if m.isreg():
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            with os.fdopen(fd, "wb") as out:
                self._copy(tf.extractfile(m), out)
                out.flush()
                self._meta(path, m, fd=fd)
            self.files.add(rel)
            return
        elif m.issym():
            os.symlink(m.linkname, path)
            self.links.add(rel)
        elif m.islnk():
            target = check_path(m.linkname[5:]) if m.linkname.startswith("data/") else None
            if target not in self.files:
                raise TransferError("a hard link in the device file points outside it")
            os.link(os.path.join(self.data_dir, target), path, follow_symlinks=False)
            return                      # its metadata is its target's
        else:
            raise TransferError("{!r} is a kind of file a device file can't hold".format(rel[:120]))
        self._meta(path, m)

    def _check_on_the_way(self, rel: str) -> None:
        parts = rel.split("/") if rel else []
        for i in range(1, len(parts)):
            prefix = "/".join(parts[:i])
            if prefix in self.links:
                raise TransferError("the device file writes through a link it made ({!r})".format(prefix[:120]))
        if rel:
            parent = os.path.dirname(os.path.join(self.data_dir, rel))
            if not os.path.realpath(parent).startswith(os.path.realpath(self.data_dir)):
                raise TransferError("the device file reaches outside the device")

    def _copy(self, src, out) -> None:
        while True:
            try:
                chunk = src.read(COPY_BUF)
            except tarfile.TarError as e:       # cut short in the middle of a file
                raise TransferError("the device file is damaged ({})".format(e)) from None
            if not chunk:
                return
            self.written += len(chunk)
            if self.max_bytes is not None and self.written > self.max_bytes:
                raise TransferError("the device file unpacks to more than this PC has room for", "Failed")
            out.write(chunk)

    def _meta(self, path: str, m: tarfile.TarInfo, is_dir: bool = False, fd: Optional[int] = None) -> None:
        """Owner, extended attributes, mode and time: on fd when given (a file just written),
        else on path itself, never through a link (a directory's mode waits for finish())."""
        if fd is not None:
            os.fchown(fd, m.uid, m.gid)
        else:
            os.chown(path, m.uid, m.gid, follow_symlinks=False)
        for key, value in m.pax_headers.items():
            if key.startswith(XATTR_KEY):
                attr = key[len(XATTR_KEY):]
                if attr.startswith(XATTRS_KEPT):
                    try:
                        if fd is not None:
                            os.setxattr(fd, attr, base64.b64decode(value))
                        else:
                            os.setxattr(path, attr, base64.b64decode(value), follow_symlinks=False)
                    except (OSError, ValueError):
                        pass
        if m.issym():
            return
        mode = m.mode & 0o1777          # no setuid or setgid from a file
        if is_dir:
            self.dirs.append((path, mode, m.mtime))
            return
        os.fchmod(fd, mode)
        os.utime(fd, (m.mtime, m.mtime))

    def finish(self) -> None:
        """Directories' modes and times, deepest first, now their contents are in: each opened
        without following a link, and changed through what was opened."""
        for path, mode, mtime in sorted(self.dirs, key=lambda d: d[0].count("/"), reverse=True):
            fd = os.open(path, DIR_FLAGS)
            try:
                os.fchmod(fd, mode)
                os.utime(fd, (mtime, mtime))
            finally:
                os.close(fd)

    def _wallpaper(self, tf: tarfile.TarFile, m: tarfile.TarInfo) -> None:
        from .wallpaper import IMAGE_MAGIC, WALLPAPER_MAX
        if not m.isreg() or m.size > WALLPAPER_MAX:
            return
        data = tf.extractfile(m).read(WALLPAPER_MAX + 1)
        if data.startswith(IMAGE_MAGIC):
            os.makedirs(os.path.dirname(self.wallpaper), mode=0o755, exist_ok=True)
            from ..files import write_atomic
            write_atomic(self.wallpaper, data, 0o644)

    def _extra(self, tf: tarfile.TarFile, m: tarfile.TarInfo) -> None:
        if self.extras_out is None or not (m.isreg() and extra_name_ok(m.name) and m.size <= EXTRA_MAX):
            return
        self.extras_bytes += m.size
        if self.extras_bytes > EXTRAS_MAX:
            return
        data = tf.extractfile(m).read(EXTRA_MAX + 1)
        info = tarfile.TarInfo(m.name)
        info.size, info.mode, info.mtime = len(data), 0o600, m.mtime
        self.extras_out.addfile(info, io.BytesIO(data))


def check_path(rel: str) -> str:
    """A member's path inside data/: relative, no "..", no empty or "." parts."""
    if not rel or rel.startswith("/") or "\0" in rel or len(rel) > 4096:
        raise TransferError("a path in the device file is not allowed ({!r})".format(rel[:120]))
    parts = rel.rstrip("/").split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise TransferError("a path in the device file is not allowed ({!r})".format(rel[:120]))
    return "/".join(parts)


def tree_size(root: str) -> int:
    total = 0
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for f in filenames:
            try:
                st = os.lstat(os.path.join(dirpath, f))
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode):
                total += st.st_size
    return total
