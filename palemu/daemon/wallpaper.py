# SPDX-License-Identifier: GPL-3.0-or-later
"""A device's default wallpaper, bound read-only into Android."""
import contextlib
import os
from typing import Optional

from ..files import write_atomic
from ..instance import Instance


# Android's root is read-only: the wallpaper's directory is bound on vendor_extra, an empty one
# stock uses only for the host's /vendor on Halium phones (never on a PC: MAINLINE)
SHARE_IN_ANDROID = "vendor_extra"
WALLPAPER_IN_ANDROID = SHARE_IN_ANDROID + "/wallpaper"
WALLPAPER_MAX = 20 << 20
IMAGE_MAGIC = (b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n")      # JPEG, PNG


def share_dir(inst: Instance) -> str:
    return os.path.join(inst.dir, "share")


def wallpaper_path(inst: Instance) -> str:
    return os.path.join(share_dir(inst), "wallpaper")


def set_wallpaper(inst: Instance, src_fd: Optional[int]) -> None:
    """The instance's default wallpaper from an open image (a JPEG or PNG the user passed), or
    none with src_fd None. Kept root-owned in the instance's directory and bound read-only into
    Android at its next start (write_lxc_config, write_props)."""
    path = wallpaper_path(inst)
    if src_fd is None:
        with contextlib.suppress(FileNotFoundError):
            os.remove(path)
        return
    with os.fdopen(src_fd, "rb", closefd=False) as f:
        data = f.read(WALLPAPER_MAX + 1)
    if len(data) > WALLPAPER_MAX:
        raise ValueError("the image is over {} MB".format(WALLPAPER_MAX >> 20))
    if not data.startswith(IMAGE_MAGIC):
        raise ValueError("the wallpaper must be a JPEG or PNG image")
    os.makedirs(share_dir(inst), mode=0o755, exist_ok=True)
    os.chmod(share_dir(inst), 0o755)
    write_atomic(path, data, 0o644)

