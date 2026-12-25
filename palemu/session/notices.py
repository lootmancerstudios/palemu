# SPDX-License-Identifier: GPL-3.0-or-later
"""Desktop notifications from a device's session."""
import dbus

TIMEOUT_MS = 4000


def notify(summary: str, body: str, icon: str = "camera-photo-symbolic") -> None:
    """Show a notification; without a notification server, nothing happens."""
    # a file's name may hold what isn't text, which D-Bus doesn't take
    summary, body = (s.encode("utf-8", "replace").decode() for s in (summary, body))
    try:
        n = dbus.Interface(dbus.SessionBus().get_object("org.freedesktop.Notifications",
                                                        "/org/freedesktop/Notifications"),
                           "org.freedesktop.Notifications")
        n.Notify("palemu", 0, icon, summary, body, [], {}, TIMEOUT_MS)
    except dbus.DBusException:
        pass
