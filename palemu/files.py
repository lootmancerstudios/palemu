# SPDX-License-Identifier: GPL-3.0-or-later
"""Writing a file so a reader never sees half of it, and reading back the small JSON files Palemu
keeps. Only the standard library: the daemon, the device windows and the GUI all use it."""
import json
import os


def write_atomic(path: str, data, mode: int = 0o644, makedirs: bool = False, durable: bool = False) -> None:
    """Write text or bytes to path through a temporary file beside it, then put it in place.

    The temporary file is made with mode (a private file is never readable by others meanwhile)
    and never through a symlink. makedirs: create path's directory first. durable: on the disk
    before this returns; without it, a power cut soon afterwards can leave an empty file."""
    if makedirs:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC, mode)
    try:
        with os.fdopen(fd, "wb" if isinstance(data, bytes) else "w") as f:
            f.write(data)
            if durable:
                f.flush()
                os.fsync(f.fileno())
        os.chmod(tmp, mode)             # whatever the umask, or a temporary file left from before
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    if durable:
        sync_dir(os.path.dirname(path) or ".")


def sync_dir(path: str) -> None:
    """Have the names in a folder (a file put there or renamed) reach the disk."""
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.fsync(fd)
    except OSError:
        pass            # a filesystem that can't: the file is in place all the same
    finally:
        os.close(fd)


def write_json(path: str, data, mode: int = 0o644, makedirs: bool = False) -> None:
    write_atomic(path, json.dumps(data), mode, makedirs)


def read_json(path: str) -> dict:
    """A JSON object from path; {} when it's missing, unreadable or not an object."""
    try:
        with open(path) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}
