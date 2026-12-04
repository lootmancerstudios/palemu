# SPDX-License-Identifier: GPL-3.0-or-later
"""Where a device's screenshots and recordings go: a folder of its own under the user's Pictures
or Videos, Palemu/<device name>."""
import os
import time

from gi.repository import GLib

from .. import paths


def new_file(special, default: str, name: str, iid: str, prefix: str, ext: str) -> str:
    """A path for a new <prefix>_<date>-<time>.<ext> of the device's, its folder made if needed.
    special: the GLib.UserDirectory it goes under; default: that folder when the desktop names
    none. name: the device's, which may be anything a file name may not."""
    base = GLib.get_user_special_dir(special) or os.path.expanduser(default)
    folder = os.path.join(base, "Palemu", paths.safe_name(name, "Instance " + iid))
    os.makedirs(folder, exist_ok=True)
    return os.path.join(folder, "{}_{}.{}".format(prefix, time.strftime("%Y%m%d-%H%M%S"), ext))
