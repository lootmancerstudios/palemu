# SPDX-License-Identifier: GPL-3.0-or-later
"""Voice typing for one device: the mic button's press and release, from the window's proxy.

The worker (voice/worker.py) records and transcribes; this shows its words in the window's pill
and types its text into Android with `adb shell input text`, as key presses: neither the PC's
clipboard nor Android's is touched. That types English letters, digits and punctuation; accented
letters and typographic quotes are typed as their plain forms first (é as e, ’ as ').

On Android 13 the text is typed only into a text box: with none open (an app's
mServedInputConnection is null), the pill says so instead of the keys landing on the game.
`palemu type` (and the devices following this one in input sync) come the same way.
"""
import base64
import binascii
import logging
import os
import queue
import re
import shlex
import threading
import unicodedata
from typing import Optional

from gi.repository import GLib

from .. import syncgroup, windowcontrol
from ..client import open_tool
from ..voice import config, pack
from ..voice.client import WorkerClient

log = logging.getLogger("palemu")

TEXT_MAX = 1000                 # characters typed at once: `input text` types about 60 a second
KEYCODE_ENTER = 66
# dumpsys input_method, Android 13: the input connection of the window in focus. null: no text box
SERVED_RE = re.compile(r"^\s*mServedInputConnection=(\S+)", re.M)
PLAIN = {"‘": "'", "’": "'", "‚": "'", "“": '"', "”": '"', "„": '"',
         "–": "-", "—": "-", "…": "...", " ": " ", "ß": "ss", "æ": "ae",
         "Æ": "AE", "œ": "oe", "Œ": "OE", "ø": "o", "Ø": "O", "ł": "l"}


def b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def unb64(word: str) -> Optional[str]:
    try:
        return base64.b64decode(word, validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return None


def plain_text(text: str) -> Optional[str]:
    """text in printable ASCII (accents dropped, typographic quotes and dashes made plain), or
    None when something in it has no plain form (another script, an emoji)."""
    text = "".join(PLAIN.get(c, c) for c in " ".join(text.split()))
    text = "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))
    if not text or any(not (32 <= ord(c) < 127) for c in text):
        return None
    return text[:TEXT_MAX]


def input_text_word(text: str) -> str:
    """Plain text for `adb shell input text`, as one shell word. input turns %s into a space, so
    spaces are written that way; a % before anything else is typed as itself."""
    return shlex.quote(text.replace(" ", "%s"))


def text_box_open(dump: str) -> Optional[bool]:
    """Whether Android has a text box ready for typing, from `dumpsys input_method`; None when
    the output doesn't say (other Android versions): then it's typed anyway."""
    m = SERVED_RE.search(dump or "")
    if not m:
        return None
    return m.group(1) != "null"


class VoiceMixin:
    """On the device's Session (main.py)."""

    def voice_start(self) -> None:
        cfg = config.load()
        if not cfg["on"] or not pack.installed(cfg["model"]):
            self._voice_to_window("voice end")
            open_tool(self.iid, "voice")            # set it up (gui/voice.py)
            return
        if getattr(self, "voice_client", None) is None:
            self.voice_client = WorkerClient(lambda m: GLib.idle_add(self._voice_heard, m))
        self.voice_cfg = cfg
        self._voice_to_window("voice look " + cfg["look"])
        self.voice_client.start(cfg)

    def voice_finish(self) -> None:
        if getattr(self, "voice_client", None):
            self.voice_client.stop()

    def voice_cancel(self) -> None:
        if getattr(self, "voice_client", None):
            self.voice_client.cancel()

    def voice_close(self) -> None:
        if getattr(self, "voice_jobs", None):
            self.voice_jobs.put(None)
            self.voice_jobs = None
        if getattr(self, "voice_client", None):
            self.voice_client.close()
            self.voice_client = None

    def type_line(self, ev: str) -> None:
        """"action type B64 ENTER" from the proxy: `palemu type`, or the device this one follows."""
        words = ev.split()
        text = unb64(words[2]) if len(words) == 4 else None
        if text:
            self._voice_queue(text, words[3] == "1", False)

    def _voice_queue(self, *job) -> None:
        """Have a text typed (_voice_type's arguments) after those that came before it: two typed
        at once would mix their letters."""
        if getattr(self, "voice_jobs", None) is None:
            self.voice_jobs = queue.SimpleQueue()
            threading.Thread(target=self._voice_typist, args=(self.voice_jobs,), daemon=True,
                             name="voice-type").start()
        self.voice_jobs.put(job)

    def _voice_typist(self, jobs) -> None:
        for job in iter(jobs.get, None):
            try:
                self._voice_type(*job)
            except Exception:  # noqa: BLE001  the next one is typed all the same
                log.exception("voice typing")

    # -- the worker's answers (main loop) -------------------------------------------------------

    def _voice_heard(self, msg: dict) -> bool:
        if isinstance(msg.get("level"), (int, float)):
            self._voice_to_window("voice level {}".format(int(max(0, min(1, msg["level"])) * 100)))
        elif isinstance(msg.get("partial"), str):
            self._voice_to_window("voice partial " + b64(msg["partial"][:TEXT_MAX]))
        elif msg.get("final") == "":
            self._voice_to_window("voice say quiet")
        elif isinstance(msg.get("final"), str):
            cfg = getattr(self, "voice_cfg", None) or config.load()
            self._voice_queue(msg["final"], cfg["enter"], cfg["sync"])
        elif isinstance(msg.get("error"), str):
            log.warning("voice typing: %s", msg["error"])
            self._voice_to_window("voice say error " + b64(msg["error"][:200]))
        return False

    def _voice_type(self, text: str, enter: bool, sync: bool) -> None:
        """In a thread (adb takes a moment): type text into Android's text box in focus."""
        plain = plain_text(text)
        if plain is None:
            self._voice_to_window("voice say unsupported " + b64(text[:TEXT_MAX]))
            return
        boxes = self._voice_adb(["shell", "dumpsys", "input_method"])
        if boxes is None:
            return self._voice_unreachable()
        if text_box_open(boxes) is False:
            self._voice_to_window("voice say nobox " + b64(plain))
            return
        if self._voice_adb(["shell", "input", "text", input_text_word(plain)]) is None or \
                enter and self._voice_adb(["shell", "input", "keyevent", str(KEYCODE_ENTER)]) is None:
            return self._voice_unreachable()
        self._voice_to_window("voice say typed " + b64(plain))
        if sync:
            self._voice_sync(plain, enter)

    def _voice_sync(self, text: str, enter: bool) -> None:
        """The devices following this one in input sync type the text too (syncgroup.py)."""
        members = syncgroup.read()
        if self.iid not in members:
            return
        for other in members:
            if other != self.iid:
                windowcontrol.send(other, "type {} {}".format(b64(text), "1" if enter else "0"))

    def _voice_unreachable(self) -> None:
        log.warning("voice typing: adb couldn't type (serial %s)", getattr(self, "adb_serial", None))
        self._voice_to_window("voice say error " + b64("Android didn't take the text. Is it still starting?"))

    def _voice_adb(self, args: list) -> Optional[str]:
        """What adb printed, or None when it couldn't reach Android."""
        serial = getattr(self, "adb_serial", None)
        return self.adb_ok(["-s", serial] + args) if serial else None

    def _voice_to_window(self, line: str) -> None:
        try:
            os.write(self.rotation_w, (line + "\n").encode("ascii"))
        except (OSError, AttributeError):
            pass
