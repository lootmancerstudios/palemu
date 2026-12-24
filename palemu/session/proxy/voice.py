# SPDX-License-Identifier: GPL-3.0-or-later
"""Voice typing in the window: the mic button held, and its pill on the picture.

Pressing the toolbar's mic button tells the session (session/voice.py), which records,
transcribes and types; letting go over it finishes, anywhere else (or Esc) cancels. The session's
answers come back as lines (server._session_line): "voice look LOOK" and "voice level N" (0-100)
while held, "voice partial B64" with the words so far, then "voice say KIND [B64]" for how it
went, or "voice end" when there was nothing to do.

The pill has a surface of its own over the bottom half of the picture (voice_draw.py draws it),
redrawn every FRAME_S while it moves, so the game's picture and the controls' overlay are never
redrawn for it.
"""
import base64
import binascii
import collections
import time
from typing import Optional

from .. import voice_draw as vd
from .. import wlproto as P
from ..wlproto import KEY_ESC, msg

HOLD_ACTIONS = ("voice",)
SHOW_S = 2.5                    # a pill after typing (or not) stays this long
WORKING_MAX_S = 60              # "Typing…" for this long: no answer is coming
FRAME_S = 1 / 15                # while listening or typing, the pill is redrawn this often
KEYBOARD = 0.36                 # of the picture: Android's on-screen keyboard; the pill goes above it
LEVEL_EASE = 0.35               # how far the drawn level moves towards the heard one each frame
TEXT_MAX = 4000                 # characters shown; a minute's speech is well under it
# KIND -> (title, extra line) for the pill
SAYINGS = {
    "listening": ("Listening", "Release to type · drag off or Esc to cancel"),
    "working": ("Typing…", ""),
    "typed": ("Typed", ""),
    "quiet": ("Didn't catch that", "Nothing was typed"),
    "nobox": ("No text box is open", "Click one first, then hold the mic again"),
    "unsupported": ("Couldn't type that", "Only English letters, digits and punctuation can be typed"),
    "error": ("Voice typing failed", ""),
}


def encode(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def decode(word: bytes) -> Optional[str]:
    try:
        return base64.b64decode(word, validate=True).decode("utf-8")[:TEXT_MAX]
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return None


class VoiceMixin:
    def voice_init(self) -> None:
        self.voice_on = False          # the mic button is held
        self.voice_pill = None         # (kind, text) on the picture, or None
        self.voice_due = None          # (when,): the next frame, or the pill's end
        self.voice_look = "capsule"    # the user's choice (voice/config.py), from the session
        self.voice_heard = 0.0         # the voice's level, 0..1, as last heard
        self.voice_level = 0.0         # as drawn: eased towards voice_heard
        self.voice_levels = collections.deque(maxlen=vd.BARS)
        self.voice_since = 0.0         # when the button went down
        self.voice_let_go = 0.0        # when it was let go: how long "Typing…" has shown
        self.voice_shown = False       # the pill's surface has pixels
        self.voice_size = None         # the picture's size it was drawn for
        self.voice_pos = None          # where its band is on the window

    # -- the button ---------------------------------------------------------------------------

    def hold_start(self, action: str) -> None:
        if action != "voice" or self.voice_on:
            return
        self.voice_on = True
        self.voice_since = time.monotonic()
        self.voice_heard = self.voice_level = 0.0
        self.voice_levels.clear()
        self._voice_show("listening", "")
        self.emit("action voice start")
        self._redraw("toolbar")

    def hold_end(self, action: str, over: bool) -> None:
        """The button let go: over it, the text is typed; elsewhere, it's dropped."""
        if action != "voice" or not self.voice_on:
            return
        self.voice_on = False
        self.emit("action voice " + ("finish" if over else "cancel"))
        if not over:
            self._voice_hide()
        elif self.voice_pill and self.voice_pill[0] == "listening":
            self.voice_let_go = time.monotonic()
            self._voice_show("working", self.voice_pill[1])
        # else it failed while held: what went wrong stays, or has been read already
        self._redraw("toolbar")

    def voice_key(self, key: int, state: int) -> bool:
        """Esc while the button is held cancels; True when the key was ours."""
        if not self.voice_on or key != KEY_ESC:
            return False
        if state == 1:
            self.pressed = None
            self.hold_end("voice", over=False)
        return True

    # -- the session's answers ----------------------------------------------------------------

    def voice_line(self, words: list) -> None:
        """voice look LOOK | voice level N | voice partial B64 | voice say KIND [B64] | voice end"""
        cmd = words[0] if words else b""
        if cmd == b"look" and len(words) == 2 and words[1].decode("ascii", "replace") in vd.LOOKS:
            self.voice_look = words[1].decode("ascii")
        elif cmd == b"level" and len(words) == 2 and words[1].isdigit():
            self.voice_heard = min(int(words[1]), 100) / 100
        elif cmd == b"partial" and len(words) == 2 and self.voice_pill and \
                self.voice_pill[0] in ("listening", "working"):
            text = decode(words[1])
            if text is not None:
                self.voice_pill = (self.voice_pill[0], text)
        elif cmd == b"say" and len(words) in (2, 3) and words[1].decode("ascii", "replace") in SAYINGS:
            text = decode(words[2]) if len(words) == 3 else ""
            self._voice_show(words[1].decode("ascii"), text or "")
        elif cmd == b"end":
            self.voice_on = False
            self._voice_hide()
            self._redraw("toolbar")

    def voice_step(self, now: float) -> bool:
        """The pill's next frame, or its time is up (tick)."""
        self.voice_due = None
        if not self.voice_pill:
            return False
        if self.voice_pill[0] not in ("listening", "working"):
            self._voice_hide()
            return True
        if self.voice_pill[0] == "working" and now - self.voice_let_go > WORKING_MAX_S:
            self._voice_show("error", "It took too long. Try again.")
            return True
        if self.voice_pill[0] == "listening":
            self.voice_level += (self.voice_heard - self.voice_level) * LEVEL_EASE
            self.voice_levels.append(self.voice_level)
            self._redraw("toolbar")            # the mic's ring follows the voice
        self._voice_draw()
        self.voice_due = (now + FRAME_S,)
        return True

    # -- the surface --------------------------------------------------------------------------

    def voice_create(self, f: dict) -> None:
        """The pill's surface, made with the overlay's; it takes no input."""
        self._frame_part(f, "voice", self.window.surface)
        region = self.new_id("region")
        self.to_server(msg(self.my_globals["wl_compositor"], P.WL_COMPOSITOR_CREATE_REGION, "n", region))
        self.to_server(msg(f["voice"], P.WL_SURFACE_SET_INPUT_REGION, "o", region))
        self.to_server(msg(region, P.WL_REGION_DESTROY))

    def voice_messages(self) -> list:
        """Its place: the bottom band of the picture (with the toplevel's commit)."""
        f = self.window.frame if self.window else None
        if not f or "voice" not in f:
            return []
        if self.voice_pill and self.content_size() != self.voice_size:
            self._voice_draw()                 # the picture's size changed
        self.voice_pos = self._voice_position()
        return [msg(f["voice_sub"], P.WL_SUBSURFACE_SET_POSITION, "ii", *self.voice_pos)]

    def _voice_position(self) -> tuple:
        """The band's top-left: the picture's bottom, or just above Android's keyboard while it shows."""
        ox, oy = self.content_offset()
        _w, h = self.content_size()
        # the pill keeps vd.MARGIN of its band clear below it: above the keyboard, a small gap is enough
        lift = round(h * KEYBOARD - vd.band_height(h) * vd.MARGIN + 12) if self.cfg.ime else 0
        return int(ox), int(oy + h - vd.band_height(h) - lift)

    def voice_level_ring(self) -> Optional[float]:
        """The mic button's ring while held: the voice's level, for the toolbar."""
        return self.voice_level if self.voice_on else None

    def _voice_draw(self) -> None:
        f = self.window.frame if self.window else None
        if not f or "voice" not in f:
            return
        w, h = self.voice_size = self.content_size()
        kind, text = self.voice_pill
        title, extra = SAYINGS[kind]
        state = {"kind": kind, "title": title, "extra": extra, "text": text, "level": self.voice_level,
                 "levels": tuple(self.voice_levels), "held": time.monotonic() - self.voice_since,
                 "phase": time.monotonic() % 60}
        pos = self._voice_position()
        if pos != self.voice_pos:              # the keyboard came or went: it applies with the window's commit
            self.voice_pos = pos
            self.to_server(msg(f["voice_sub"], P.WL_SUBSURFACE_SET_POSITION, "ii", *pos))
        pixels = vd.render(self.voice_look, w, vd.band_height(h), self._out_scale(), state)
        self._attach(f["voice"], *pixels, self._out_scale())
        self.voice_shown = True

    def _voice_show(self, kind: str, text: str) -> None:
        self.voice_pill = (kind, text)
        self._voice_draw()
        moving = kind in ("listening", "working")
        self.voice_due = (time.monotonic() + (FRAME_S if moving else SHOW_S),)

    def _voice_hide(self) -> None:
        self.voice_due = None
        self.voice_pill = None
        f = self.window.frame if self.window else None
        if self.voice_shown and f and "voice" in f:
            self.voice_shown = False
            self.to_server(msg(f["voice"], P.WL_SURFACE_ATTACH, "oii", 0, 0, 0))
            self.to_server(msg(f["voice"], P.WL_SURFACE_COMMIT))
