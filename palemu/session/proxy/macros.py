# SPDX-License-Identifier: GPL-3.0-or-later
"""Macros (macrostore.py): record what is done on Android, then play it again.

The device's Macros window (gui/macros.py, opened from the toolbar) and `palemu macros` drive it
through the control socket: "macro record" starts recording, "macro stop" ends a recording (saved
under the date and time, to be named in the window) or what is playing, "macro play <id>" plays
one. Everything that reaches Android while recording is kept with its time: touches, the left mouse
button, the game controls' and pad's fingers, keys (sync.py captures them). A macro plays as many
times as it says, at its speed, with its pause between runs; F1-F10 play the macros given them as
shortcuts, and the same key or Esc stops. A macro played on a device in an input sync group plays
on the whole group.

Played fast, a tap would be over within one of the game's frames, and a game that reads its touches
once a frame never sees it. So a finger or a key that went down stays down for a frame before it
goes up, and stays up for one before it goes down again (MIN_HOLD_S): the fastest speeds are as fast
as touches can still be told apart. Moves of one finger that fall in the same step are one move.

What is recording or playing is written to macro-state in the device's runtime directory, which
the Macros window watches.
"""
import os
import time
from typing import Optional

from ... import files
from ... import macrostore as ms
from ...windowcontrol import MACRO_STATE, state_path
from ..wlproto import KEY_ESC

MESSAGE_S = 4.0             # how long "Saved" and the like stay on the picture
MIN_HOLD_S = 0.016          # a finger or key keeps its state this long while playing: a frame


def _state_of(words: list) -> Optional[str]:
    """What a step puts down or lifts (a finger's name, or a key), or None for a move."""
    if words[0] in ("down", "up"):
        return words[1]
    if words[0] == "key":
        return "key " + words[1]
    return None


class MacroMixin:
    """Records and plays macros."""

    def macro_init(self) -> None:
        self.mac_rec = None          # recording: {"start", "events", "down"}
        self.mac_play = None         # playing: {"id", "events", "start", "i", "run", "macro", "keys"}
        self.mac_msg = ""            # what the overlay says after a recording
        self.macro_due = None        # (monotonic time,) of the next event to play
        self.mac_keys = {}           # shortcut code -> macro id
        self.mac_stamp = None        # the macros folder's change time when mac_keys was read

    # -- recording ----------------------------------------------------------------------------

    def macro_record_start(self) -> None:
        if self.mac_rec or not self.window:
            return
        self.macro_stop()
        self.mac_rec = {"start": time.monotonic(), "wall": time.time(), "events": [], "down": set()}
        self.mac_msg = ""
        self._macro_state()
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
        events, saved = rec["events"], None
        if not events:
            self.mac_msg = "Nothing was recorded"
        else:
            end = events[-1][0]
            events += [(end, ["up", s]) for s in sorted(rec["down"])]       # nothing stays held
            first = events[0][0]
            app = self.cfg.app if ms.cm.valid_name(self.cfg.app or "") else None
            m = ms.Macro([(t - first, w) for t, w in events], name=ms.default_name(rec["wall"]), app=app,
                         created=time.strftime(ms.CREATED_FORMAT, time.localtime(rec["wall"])))
            try:
                ms.save(m)
                saved = m.id
                self.mac_msg = "Saved “{}”".format(m.name)
                self.emit("macro saved " + m.id)
            except (OSError, ms.MacroError) as e:
                self.mac_msg = "Couldn't save the macro: {}".format(e)
        self._macro_state(saved=saved)
        self.macro_due = (time.monotonic() + MESSAGE_S,)
        self.overlay_changed()

    # -- playing ------------------------------------------------------------------------------

    def macro_key(self, code: int, pressed: bool) -> bool:
        """A macro's shortcut plays or stops it, Esc stops one. True if the key was taken."""
        if not pressed or self.ctl_editing or self.mac_rec:
            return False
        if code == KEY_ESC and self.mac_play:
            self.swallowed_keys.add(code)
            self.macro_stop()
            return True
        if code not in ms.SHORTCUTS:
            return False
        mid = self._macro_shortcuts().get(code)
        if mid is None:
            return False             # no macro there: the key is Android's
        self.swallowed_keys.add(code)
        if self.mac_play and self.mac_play["id"] == mid:
            self.macro_stop()
        else:
            self.macro_play(mid)
        return True

    def _macro_shortcuts(self) -> dict:
        stamp = ms.dir_stamp()
        if stamp != self.mac_stamp:
            self.mac_stamp = stamp
            self.mac_keys = {m.shortcut: m.id for m in ms.list_all() if m.shortcut and not m.error}
        return self.mac_keys

    def macro_play(self, mid: str, repeat: Optional[int] = None) -> bool:
        """Play a macro (repeat overrides how many times: 0 until stopped). False if there's none."""
        m = ms.load(mid)
        if not m or not m.events or not self.window or self.mac_rec:
            return False
        self.macro_stop()
        if repeat is not None:
            m.repeat = repeat
        now = time.monotonic()
        self.mac_play = {"id": mid, "macro": m, "start": now, "i": 0, "run": 1, "keys": set(), "changed": {}}
        self.emit("macro running 1")       # eco mode keeps the device at full speed meanwhile
        self.mac_msg = ""
        self.macro_due = (now,)
        self._macro_state()
        self.overlay_changed()
        return True

    def macro_stop(self) -> None:
        play = self.mac_play
        if not play:
            return                   # macro_due may be a message's time ("Saved"): it stays
        self._macro_ended(play)

    def _macro_ended(self, play: dict) -> None:
        self._macro_let_go(play)     # while it still counts as playing: the group hears of it too
        self.mac_play = self.macro_due = None
        self.emit("macro running 0")
        self._macro_state()
        self.overlay_changed()

    def _macro_let_go(self, play: dict) -> None:
        for code in sorted(play["keys"]):
            self.replay("macro", ["key", str(code), "0"])
        play["keys"] = set()
        self.fingers_up("macro")
        self.fingers_frame()

    def macro_step(self, now: float) -> bool:
        """Play every event whose time has come; True if messages were queued."""
        play = self.mac_play
        if not play:
            if self.mac_msg:             # a message's time is up
                self.mac_msg = ""
                self.overlay_changed()
                return True
            return False
        m = play["macro"]
        elapsed = (now - play["start"]) * 1000 * m.speed
        held = None                  # when the step that had to wait may go
        while play["i"] < len(m.events) and m.events[play["i"]][0] <= elapsed:
            words = m.events[play["i"]][1]
            what = _state_of(words)
            if what is None:
                if self._macro_moves_again(play, words, elapsed):
                    play["i"] += 1
                    continue
            else:
                ready = play["changed"].get(what, 0.0) + MIN_HOLD_S
                if now < ready:
                    held = ready
                    break
                play["changed"][what] = now
            if words[0] == "key":
                (play["keys"].add if words[2] == "1" else play["keys"].discard)(int(words[1]))
            self.replay("macro", words)
            play["i"] += 1
        if held is not None:
            self.macro_due = (held,)
        elif play["i"] < len(m.events):
            self.macro_due = (play["start"] + m.events[play["i"]][0] / 1000 / m.speed,)
        elif m.repeat == 0 or play["run"] < m.repeat:
            self._macro_let_go(play)
            play["run"] += 1
            play["start"], play["i"] = now + m.pause_ms / 1000, 0
            self.macro_due = (play["start"],)
            self.overlay_changed()
        else:
            self._macro_ended(play)
        self.fingers_frame()
        return True

    @staticmethod
    def _macro_moves_again(play: dict, words: list, elapsed: float) -> bool:
        """Whether this move's finger moves again in this step: only the last one is played."""
        events, i = play["macro"].events, play["i"] + 1
        return (i < len(events) and events[i][0] <= elapsed
                and events[i][1][0] == "move" and events[i][1][1] == words[1])

    # -- from the control socket, and to the Macros window ------------------------------------

    def macro_command(self, words: list) -> None:
        """`macro record`, `macro stop`, `macro play <id> [loop | how many times]`."""
        if words == ["record"]:
            self.macro_record_start()
        elif words == ["stop"]:
            if self.mac_rec:
                self._macro_stop_recording()
            self.macro_stop()
        elif len(words) in (2, 3) and words[0] == "play" and ms.ID_RE.fullmatch(words[1]):
            times = "".join(words[2:])
            count = int(times) if times.isascii() and times.isdigit() else 0
            repeat = 0 if times == "loop" else count if 0 < count <= ms.MAX_REPEAT else None
            self.macro_play(words[1], repeat=repeat)

    def _macro_state(self, saved: Optional[str] = None) -> None:
        """What is recording or playing, for the Macros window: written only beside a live
        proxy's own socket (its runtime directory), atomically."""
        path = state_path(self.cfg.id, MACRO_STATE)
        if not os.path.isdir(os.path.dirname(path)):
            return
        rec, play = self.mac_rec, self.mac_play
        state = {"recording": bool(rec), "since": rec["wall"] if rec else None,
                 "playing": play["id"] if play else None, "saved": saved, "app": self.cfg.app or None}
        try:
            files.write_json(path, state, 0o600)
        except OSError:
            pass

    def macro_status(self) -> Optional[str]:
        if self.mac_rec:
            return "● Recording a macro"
        play = self.mac_play
        if play:
            m = play["macro"]
            runs = "" if m.repeat == 1 else " · run {}{}".format(play["run"], "" if not m.repeat else " of {}".format(m.repeat))
            return "▶ {}{} · Esc stops".format(m.name, runs)
        return self.mac_msg or None
