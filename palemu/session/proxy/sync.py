# SPDX-License-Identifier: GPL-3.0-or-later
"""Input sync (syncgroup.py): the window in front leads, the group's other windows follow.

The leader sends what reaches its Android to the followers' control sockets, one datagram a
change: touches, the left mouse button as a touch, the fingers of its controls, pad and pinch, and
keys. Positions go as fractions of the picture as shown, so devices of other sizes and
orientations land on the same spot. A follower replays them as touches of its own and keys on its
HWC's keyboard; its own input still works, and whichever window gets the focus leads.

    sync <leader id> down <slot> <x> <y> | move <slot> <x> <y> | up <slot> | key <code> <0|1>
"""
from ... import syncgroup
from .. import wlproto as P
from ..wlproto import msg
from .common import FOCUSED, rotate
from .fingers import now_ms


class SyncMixin:
    """Sends this window's input while it leads; replays the leader's while it follows."""

    def sync_init(self) -> None:
        self.sync_ptr = False        # the left button is down on Android: the pointer is a touch

    def sync_member(self) -> bool:
        return self.cfg.id in self.cfg.sync_members

    def sync_leading(self) -> bool:
        return (len(self.cfg.sync_members) > 1 and self.sync_member() and self in FOCUSED
                and self.window is not None and bool(self.res))

    # -- what reaches Android: for the followers and a macro being recorded ------------------

    def capture_touch(self, op: str, slot: str, x: float = 0.0, y: float = 0.0) -> None:
        """A touch on this window's Android (HWC coordinates)."""
        if not self.window or not self.res:
            return
        if op == "up":
            self._captured("up {}".format(slot))
            return
        fx, fy = self.touch_to_view(x, y)
        self._captured("{} {} {:.5f} {:.5f}".format(op, slot, fx, fy))

    def capture_key(self, code: int, pressed: bool) -> None:
        self._captured("key {} {}".format(code, int(pressed)))

    def _captured(self, line: str) -> None:
        self.macro_record(line)
        # a macro plays on its device's whole group, whichever window has the focus
        if self.sync_leading() or (self.mac_play and self.sync_member() and len(self.cfg.sync_members) > 1):
            self._sync_send(line)

    def _sync_send(self, line: str) -> None:
        send = getattr(self.cfg, "sync_send", None)
        if send:
            send("sync {} {}".format(self.cfg.id, line))

    def touch_to_view(self, x: float, y: float) -> tuple:
        """HWC touch coordinates as fractions of the picture as shown (view_px_to_touch's inverse)."""
        vw, vh = self.view() or (1, 1)
        if self.turn and self.res:
            nw, nh = self.natural_size()
            x, y = rotate(x, y, nw, nh, self.turn)
        return min(max(x / vw, 0.0), 1.0), min(max(y / vh, 0.0), 1.0)

    # -- following ----------------------------------------------------------------------------

    def sync_apply(self, words: list) -> None:
        """One change from the leader: words after "sync <leader id>"."""
        if not self.window or not self.res or self in FOCUSED:
            return                   # the window in front is the leader, not a follower
        if words == ["lift"]:
            self.sync_let_go()
            return
        self.replay("sync", words)

    def agent_input(self, words: list) -> None:
        """A touch or key from an AI agent (`palemu mcp`), in capture_* words."""
        if self.window and self.res:
            self.replay("agent", words)

    def replay(self, owner: str, words: list) -> None:
        """One captured change (capture_touch, capture_key) done again: its fingers are owner's."""
        if not words:
            return
        op = words[0]
        try:
            if op in ("down", "move") and len(words) == 4:
                fx, fy = (min(max(float(v), 0.0), 1.0) for v in words[2:4])
                x, y = self.view_to_touch(fx, fy)
                if op == "down" or (owner, words[1]) not in self.fingers:
                    self.finger_down((owner, words[1]), x, y)
                else:
                    self.finger_move((owner, words[1]), x, y)
            elif op == "up" and len(words) == 2:
                self.finger_up((owner, words[1]))
            elif op == "key" and len(words) == 3 and words[2] in ("0", "1"):
                code = int(words[1])
                if 0 < code < 0x300:
                    self._sync_key(code, words[2] == "1")
                    if owner in ("macro", "agent"):
                        # a macro's and an agent's keys reach the followers, and a recording
                        self._captured(" ".join(words))
        except ValueError:
            return
        self.fingers_frame()

    def _sync_key(self, code: int, pressed: bool) -> None:
        kb, w = self.keyboard, self.window
        # Android takes keys only with focus: a follower's window has none, so it gets it for the key
        focused = self.kbd_focus is not None
        if not kb or not focused and (not w or w.closing):
            return
        if not focused:
            self.to_client(msg(kb, P.WL_KEYBOARD_EV_ENTER, "uoa", self.last_serial, w.surface, b""))
        self.to_client(msg(kb, P.WL_KEYBOARD_EV_KEY, "uuuu", self.last_serial, now_ms(), code, int(pressed)))
        if not focused:
            self.to_client(msg(kb, P.WL_KEYBOARD_EV_LEAVE, "uo", self.last_serial, w.surface))

    def sync_changed(self) -> None:
        """The group changed: a window that left lets go of the leader's fingers."""
        if not self.sync_member() or len(self.cfg.sync_members) < 2:
            self.sync_let_go()
        self.overlay_changed()

    def sync_let_go(self) -> None:
        """Lift the leader's fingers on this device."""
        self.fingers_up("sync")
        self.fingers_frame()

    def sync_lift(self) -> None:
        """This window is about to stop leading: whatever it still holds down (a drag, a touch) is
        let go on the followers, which would never hear of its release. A macro playing on the
        group goes on without the focus, and lifts its own fingers."""
        held = self.fingers or self.sync_ptr or any(v[0] != "mine" for v in self.touches.values())
        if held and self.sync_leading() and not self.mac_play:
            self._sync_send("lift")

    def sync_status(self) -> str:
        m = self.cfg.sync_members
        if not self.sync_member():
            return ""
        if len(m) < 2:
            return "Sync on: click sync on a second device"
        return "Sync with " + " ".join("#" + i for i in m if i != self.cfg.id)

    def sync_toggle(self) -> None:
        """The toolbar's sync button: this device joins the group, or leaves it."""
        members = list(self.cfg.sync_members)
        if self.cfg.id in members:
            members.remove(self.cfg.id)
        else:
            members.append(self.cfg.id)
        try:
            syncgroup.write(members)
        except OSError:
            pass
