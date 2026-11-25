# SPDX-License-Identifier: GPL-3.0-or-later
"""Macros (macrostore.py): record what is done on Android, then play it again with a key.

The toolbar's record button starts recording into the app's next free slot and stops it again.
Everything that reaches Android while it runs is kept with its time: touches, the left mouse
button, the game controls' fingers, keys (sync.py captures them). F1 to F10 play the app's macros,
Shift with them plays one over and over, and the same key or Esc stops it. A macro played on the
leader of an input sync group plays on the whole group.
"""
import time
from typing import Optional

from ... import macrostore as ms

MOD_SHIFT = 1               # xkb's Shift in wl_keyboard.modifiers
KEY_ESC = 1
MESSAGE_S = 4.0             # how long "Saved: F3 plays it" and the like stay up


class MacroMixin:
    """Records and plays the app's macros."""

    def macro_init(self) -> None:
        self.mac_rec = None          # recording: {"name", "slot", "start", "events", "down"}
        self.mac_play = None         # playing: {"slot", "events", "start", "i", "loop", "keys"}
        self.mac_msg = ""            # what the overlay says after a recording
        self.macro_due = None        # (monotonic time,) of the next event to play

    def _macro_name(self) -> str:
        app = self.cfg.app or ""
        return app if ms.cm.valid_name(app) else ms.cm.DEFAULT_PROFILE

    # -- recording ----------------------------------------------------------------------------

    def macro_toggle_record(self) -> None:
        if self.mac_rec:
            self._macro_stop_recording()
            return
        if not self.window:
            return
        self.macro_stop()
        name = self._macro_name()
        taken = ms.load(name)
        slot = next((s for s in ms.SLOTS if s not in taken), None)
        if slot is None:
            self.mac_msg = "Ten macros already: delete one first (palemu macros delete)"
            self._macro_message_shown()
            return
        else:
            self.mac_rec = {"name": name, "slot": slot, "start": time.monotonic(), "events": [], "down": set()}
            self.mac_msg = ""
        self.overlay_changed()

    def macro_record(self, line: str) -> None:
        """A captured change (sync.py), kept while recording, unless a macro is playing it."""
        rec = self.mac_rec
        if not rec or self.mac_play or len(rec["events"]) >= ms.MAX_EVENTS:
            return
        words = line.split()
        t = int((time.monotonic() - rec["start"]) * 1000)
        if t > ms.MAX_MS:
            return
        if words[0] == "down":
            rec["down"].add(words[1])
        elif words[0] == "up":
            rec["down"].discard(words[1])
        rec["events"].append((t, words))

    def _macro_stop_recording(self) -> None:
        rec, self.mac_rec = self.mac_rec, None
        events = rec["events"]
        if not events:
            self.mac_msg = "Nothing was recorded"
            self._macro_message_shown()
            return
        end = events[-1][0]
        events += [(end, ["up", s]) for s in sorted(rec["down"])]       # nothing stays held
        first = events[0][0]
        macro = ms.Macro([(t - first, w) for t, w in events])
        macros = ms.load(rec["name"])
        macros[rec["slot"]] = macro
        try:
            ms.save(rec["name"], macros)
            self.mac_msg = "Saved: F{0} plays it, Shift+F{0} loops it".format(rec["slot"])
            self.emit("macro saved {} {}".format(rec["name"], rec["slot"]))
        except (OSError, ms.MacroError) as e:
            self.mac_msg = "Couldn't save the macro: {}".format(e)
        self._macro_message_shown()

    def _macro_message_shown(self) -> None:
        self.macro_due = (time.monotonic() + MESSAGE_S,)
        self.overlay_changed()

    # -- playing ------------------------------------------------------------------------------

    def macro_key(self, code: int, pressed: bool) -> bool:
        """F1-F10 play the app's macros, Esc stops one. True if the key was a macro's."""
        if not pressed or self.ctl_editing or self.mac_rec:
            return False
        if code == KEY_ESC and self.mac_play:
            self.swallowed_keys.add(code)
            self.macro_stop()
            return True
        slot = ms.key_slot(code)
        if slot is None:
            return False
        if self.mac_play and self.mac_play["slot"] == slot:
            self.swallowed_keys.add(code)
            self.macro_stop()
            return True
        if not self.macro_play(slot, loop=bool(self.mods & MOD_SHIFT)):
            return False             # no macro there: the key is Android's
        self.swallowed_keys.add(code)
        return True

    def macro_play(self, slot: int, loop: bool = False) -> bool:
        macro = ms.load(self._macro_name()).get(slot)
        if not macro or not macro.events or not self.window:
            return False
        self.macro_stop()
        now = time.monotonic()
        self.mac_play = {"slot": slot, "events": macro.events, "start": now, "i": 0, "loop": loop, "keys": set()}
        self.mac_msg = ""
        self.macro_due = (now,)
        self.overlay_changed()
        return True

    def macro_stop(self) -> None:
        play, self.mac_play, self.macro_due = self.mac_play, None, None
        if not play:
            return
        for code in sorted(play["keys"]):
            self.replay("macro", ["key", str(code), "0"])
        self.fingers_up("macro")
        self.fingers_frame()
        self.overlay_changed()

    def macro_step(self, now: float) -> bool:
        """Play every event whose time has come; True if messages were queued."""
        play = self.mac_play
        if not play:
            if self.mac_msg:             # a message's time is up
                self.mac_msg = ""
                self.overlay_changed()
                return True
            return False
        events = play["events"]
        elapsed = (now - play["start"]) * 1000
        while play["i"] < len(events) and events[play["i"]][0] <= elapsed:
            words = events[play["i"]][1]
            if words[0] == "key":
                (play["keys"].add if words[2] == "1" else play["keys"].discard)(int(words[1]))
            self.replay("macro", words)
            play["i"] += 1
        if play["i"] < len(events):
            self.macro_due = (play["start"] + events[play["i"]][0] / 1000,)
        elif play["loop"]:
            self.fingers_up("macro")
            play["start"], play["i"] = now + ms.LOOP_GAP_MS / 1000, 0
            self.macro_due = (play["start"],)
        else:
            self.mac_play = self.macro_due = None
            self.fingers_up("macro")
            self.overlay_changed()
        self.fingers_frame()
        return True

    def macro_command(self, words: list) -> None:
        """`palemu macros record|stop|play <slot> [loop] <id>`, through the control socket."""
        if words == ["record"]:
            self.macro_toggle_record()
        elif words == ["stop"]:
            if self.mac_rec:
                self._macro_stop_recording()
            self.macro_stop()
        elif len(words) in (2, 3) and words[0] == "play" and words[1].isdigit() and int(words[1]) in ms.SLOTS:
            self.macro_play(int(words[1]), loop=words[2:] == ["loop"])

    def macro_status(self) -> Optional[str]:
        if self.mac_rec:
            return "● Recording F{} · the record button stops".format(self.mac_rec["slot"])
        if self.mac_play:
            return "▶ F{}{} · Esc stops".format(self.mac_play["slot"], " looping" if self.mac_play["loop"] else "")
        return self.mac_msg or None
