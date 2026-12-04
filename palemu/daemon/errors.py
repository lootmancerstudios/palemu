# SPDX-License-Identifier: GPL-3.0-or-later
"""The daemon's D-Bus errors."""
import dbus.exceptions

ERR = "com.palemu.Palemu.Error"


class Error(dbus.exceptions.DBusException):
    """An error the caller gets by name, com.palemu.Palemu.Error.<kind>: NotFound, AccessDenied,
    InvalidArgs, Busy, NotRunning, LimitReached, Exists, or Failed for the rest."""

    def __init__(self, msg, kind: str = "Failed"):
        super().__init__(str(msg), name=ERR + "." + kind)


def not_running(iid: str) -> Error:
    return Error("instance #{} is not running".format(iid), "NotRunning")
