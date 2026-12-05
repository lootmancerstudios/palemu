# SPDX-License-Identifier: GPL-3.0-or-later
"""Host-side binder services for one device, run in its session process.

They do what stock Waydroid's services/{clipboard,notification,user}_manager.py do, but are
registered on the session's main loop (no threads, no module globals) and kept to this device:
notifications are labelled with its name, and its app entries never touch stock's
waydroid.*.desktop files.

Registration uses add_service_sync() (the async variant is broken in python3-gbinder); only this
device's session process can be affected by a stalled call.
"""
import collections
import logging
import shutil
import subprocess
import time
from typing import Callable, Optional

import dbus

from .. import stock

log = logging.getLogger("palemu.session")

NO_EXCEPTION = 0            # an AIDL reply's first word
FAILED = -99999             # Android raises a RemoteException for it
CLIPBOARD_TIMEOUT_S = 2
TEXT = "text/plain;charset=utf-8"

# Handlers take (code, reader, reply) and return whether they knew the transaction
Handler = Callable[..., bool]


class BinderService:
    """One service object in Android's service manager, answered by handler."""

    def __init__(self, sm, name: str, iface: str, handler: Handler):
        self.sm = sm
        self.name = name
        self.handler = handler
        self.obj = sm.new_local_object(iface, self._handle)
        self.register()

    def register(self) -> None:
        """Also on each start of Android's service manager: the session's one presence handler
        calls it (gbinder keeps one handler per ServiceManager, the last one added)."""
        if self.sm.is_present():
            status = self.sm.add_service_sync(self.name, self.obj)
            if status:
                log.error("failed to register %s: %s", self.name, status)
            else:
                log.debug("registered %s", self.name)

    def _handle(self, req, code, flags):
        reader = req.init_reader()
        reply = self.obj.new_reply()
        try:
            ok = self.handler(code, reader, reply)
        except Exception:  # noqa: BLE001
            log.exception("%s: transaction %s failed", self.name, code)
            ok = False
        return reply, (0 if ok else FAILED)

    def close(self) -> None:
        try:
            self.obj.drop()
        except Exception:  # noqa: BLE001
            pass


# -- clipboard --------------------------------------------------------------------------------

class Clipboard:
    """Android's clipboard and the host's, through wl-copy and wl-paste (xclip on X11).

    In "focus" mode Android's reads of the host clipboard are answered only while the device's
    window has keyboard focus, so a background app can't silently read what was copied on the host
    (passwords), nor replace it; "always" answers them any time."""

    def __init__(self, x11: bool, gated: bool, focused: Callable[[], bool]):
        self.gated, self.focused = gated, focused
        if x11:
            self.copy = ["xclip", "-selection", "clipboard", "-in", "-target", "UTF8_STRING"]
            self.paste = ["xclip", "-selection", "clipboard", "-out", "-target", "UTF8_STRING"]
        else:
            self.copy = ["wl-copy", "--type", TEXT]
            self.paste = ["wl-paste", "--no-newline", "--type", TEXT]

    def installed(self) -> bool:
        return bool(shutil.which(self.copy[0]) and shutil.which(self.paste[0]))

    def allowed(self) -> bool:
        return not self.gated or self.focused()

    def set_host(self, text: str) -> None:
        """Android copied: the host's clipboard gets it."""
        if not self.allowed():
            return
        try:
            # On stdin: as an argument, text over 128 KiB exceeds the kernel's limit and fails.
            # The type is explicit, or wl-copy would guess it from what stdin looks like.
            subprocess.run(self.copy, input=text.encode(), timeout=CLIPBOARD_TIMEOUT_S, check=False,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            pass

    def host_text(self) -> str:
        """Android pastes: the host's clipboard, or "" when it may not have it."""
        if not self.allowed():
            return ""
        try:
            r = subprocess.run(self.paste, capture_output=True, timeout=CLIPBOARD_TIMEOUT_S)
            return r.stdout.decode("utf-8", "replace") if r.returncode == 0 else ""
        except subprocess.TimeoutExpired:
            return ""


def clipboard_service(sm, x11: bool = False, mode: str = "focus",
                      focused: Callable[[], bool] = lambda: True) -> Optional[BinderService]:
    """The clipboard service for the device's clipboard setting, or None when it shares nothing
    ("off", or no clipboard tools installed). x11: the desktop is X11, where the device's window is
    a Weston of its own whose clipboard wl-copy would reach: X11's is shared through xclip."""
    if mode == "off":
        log.info("clipboard sharing is off")
        return None
    clip = Clipboard(x11, gated=mode != "always", focused=focused)
    if not clip.installed():
        log.info("%s not installed: clipboard sharing disabled", "xclip" if x11 else "wl-clipboard")
        return None
    I = stock.tools().interfaces.IClipboard

    def handler(code, reader, reply):
        if code == I.TRANSACTION_sendClipboardData:
            clip.set_host(reader.read_string16() or "")
            reply.append_int32(NO_EXCEPTION)
            return True
        if code == I.TRANSACTION_getClipboardData:
            text = clip.host_text()
            reply.append_int32(NO_EXCEPTION)
            reply.append_string16(text)
            return True
        return False

    return BinderService(sm, I.SERVICE_NAME, I.INTERFACE, handler)


# -- notifications ----------------------------------------------------------------------------

NEW_NOTIFICATIONS_MAX = 20          # a minute, per device: an app can't flood the desktop
IMAGE_SIDE_MAX = 1024


def body_text(body: str) -> str:
    """Android's text as text: notification servers read the body as markup (links, images)."""
    return body.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def image_ok(w: int, h: int, stride: int, alpha: bool, data) -> bool:
    """A picture the notification server can read: its sizes as the data has them, and not huge."""
    channels = 4 if alpha else 3
    return (0 < w <= IMAGE_SIDE_MAX and 0 < h <= IMAGE_SIDE_MAX and stride >= w * channels
            and len(data) == stride * h)


class Notifications:
    """Android's notifications on the desktop, labelled with the device's name; their actions
    go back to Android's listeners."""

    def __init__(self, sm, inst_id: str, inst_name: str):
        t = stock.tools()
        self.I = t.interfaces.INotifications
        self.Callback = t.interfaces.INotificationCallback.INotificationCallback
        self.inst_id = inst_id
        self.inst_name = inst_name
        self.recent = collections.deque()  # when the last new ones came (NEW_NOTIFICATIONS_MAX)
        self.listeners = []
        self.pending_tokens = {}
        self.signals = []
        self.service = None
        try:
            # follow: bound to the server's current connection, a restarted notification server
            # (plasmashell, gnome-shell) would leave every later notification failing
            self.proxy = dbus.Interface(dbus.SessionBus().get_object(
                "org.freedesktop.Notifications", "/org/freedesktop/Notifications", follow_name_owner_changes=True),
                "org.freedesktop.Notifications")
        except dbus.DBusException as e:
            log.info("no notification server: %s", e)
            return
        self.signals.append(self.proxy.connect_to_signal("ActivationToken", self._on_token))
        self.signals.append(self.proxy.connect_to_signal("ActionInvoked", self._on_action))
        self.service = BinderService(sm, self.I.SERVICE_NAME, self.I.INTERFACE, self._handle)

    def _on_token(self, nid, token) -> None:
        self.pending_tokens[int(nid)] = str(token)

    def _on_action(self, nid, action_id) -> None:
        token = self.pending_tokens.pop(int(nid), "")
        for listener in list(self.listeners):
            listener.onActionInvoked(int(nid), str(action_id), token)

    def _handle(self, code, reader, reply) -> bool:
        I = self.I
        if code == I.TRANSACTION_registerListener:
            listener = self.Callback(reader.read_object())
            listener.addDeathHandler(lambda l: self.listeners.remove(l) if l in self.listeners else None)
            self.listeners.append(listener)
            reply.append_int32(NO_EXCEPTION)
            return True
        if code == I.TRANSACTION_notify:
            nid = self._notify(**self._read_notification(reader))
            reply.append_int32(NO_EXCEPTION)
            reply.append_int32(nid)
            return True
        if code == I.TRANSACTION_closeNotification:
            _, nid = reader.read_int32()
            try:
                self.proxy.CloseNotification(nid)
            except dbus.DBusException as e:
                log.warning("close notification: %s", e)
            reply.append_int32(NO_EXCEPTION)
            return True
        return False

    def _read_notification(self, reader) -> dict:
        """A notify transaction's arguments, in the wire format of stock's INotifications.py."""
        null = self.I.kNullParcelableFlag
        n = {"replaces_id": reader.read_int32()[1], "app_name": reader.read_string16(),
             "package_name": reader.read_string16(), "summary": reader.read_string16(),
             "body": reader.read_string16(), "actions": [], "image": None}
        _, count = reader.read_int32()
        for _ in range(count):
            _, flag = reader.read_int32()
            if flag != null:
                reader.read_int32()                     # the parcelable's size
                n["actions"].append((reader.read_string16(), reader.read_string16()))
        _, flag = reader.read_int32()
        if flag != null:
            reader.read_int32()
            n["image"] = (reader.read_int32()[1], reader.read_int32()[1], reader.read_int32()[1],
                          reader.read_bool()[1], reader.read_byte_array())
        n["category"] = reader.read_string16()
        n["suppress_sound"] = reader.read_bool()[1]
        n["expire_timeout"] = reader.read_int32()[1]
        n["resident"] = reader.read_bool()[1]
        n["transient"] = reader.read_bool()[1]
        n["urgency"] = reader.read_byte()[1]
        return n

    def _notify(self, replaces_id: int, app_name: str, package_name: str, summary: str, body: str,
                actions: list, image, category: str, suppress_sound: bool, expire_timeout: int,
                resident: bool, transient: bool, urgency: int) -> int:
        if not replaces_id and not self._room_for_one():
            return self.I.ID_NONE
        hints = {
            "desktop-entry": "palemu.{}".format(self.inst_id),
            "resident": dbus.Boolean(resident),
            "transient": dbus.Boolean(transient),
            "urgency": dbus.Byte(urgency),
            "suppress-sound": dbus.Boolean(suppress_sound),
        }
        if category:
            hints["category"] = category
        if image and image_ok(*image):
            w, h, stride, alpha, data = image
            hints["image-data"] = dbus.Struct([w, h, stride, alpha, 8, 4 if alpha else 3,
                                               dbus.Array(data, signature="y")])
        flat = [s for a in actions for s in a]
        label = "{} ({})".format(app_name or package_name, self.inst_name)
        try:
            return int(self.proxy.Notify(label, replaces_id, "", summary, body_text(body or ""), flat, hints,
                                         expire_timeout))
        except dbus.DBusException as e:
            log.warning("failed to post notification: %s", e)
            return self.I.ID_NONE

    def _room_for_one(self, now: Optional[float] = None) -> bool:
        """A new notification (not an update of one shown) within the minute's allowance."""
        now = time.monotonic() if now is None else now
        while self.recent and now - self.recent[0] > 60:
            self.recent.popleft()
        if len(self.recent) >= NEW_NOTIFICATIONS_MAX:
            if len(self.recent) == NEW_NOTIFICATIONS_MAX:
                log.info("%s: too many notifications, holding the rest back for a minute", self.inst_id)
                self.recent.append(now)         # logged once
            return False
        self.recent.append(now)
        return True

    def close(self) -> None:
        for s in self.signals:
            s.remove()
        if self.service:
            self.service.close()


# -- user monitor (boot readiness, app changes) -----------------------------------------------

def user_monitor_service(sm, on_unlocked: Callable[[int], None],
                         on_package: Callable[[int, str, int], None]) -> BinderService:
    """Android tells when its user is unlocked (it has booted) and when packages change."""
    I = stock.tools().interfaces.IUserMonitor

    def handler(code, reader, reply):
        if code == I.TRANSACTION_userUnlocked:
            _, uid = reader.read_int32()
            on_unlocked(uid)
            reply.append_int32(NO_EXCEPTION)
            return True
        if code == I.TRANSACTION_packageStateChanged:
            _, mode = reader.read_int32()
            pkg = reader.read_string16()
            _, uid = reader.read_int32()
            on_package(mode, pkg, uid)
            reply.append_int32(NO_EXCEPTION)
            return True
        return False

    return BinderService(sm, I.SERVICE_NAME, I.INTERFACE, handler)
