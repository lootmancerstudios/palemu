# SPDX-License-Identifier: GPL-3.0-or-later
"""A device's sound, muted on the PC (the device's mute setting).

Android plays through the user's sound server as a client whose host is the container's hostname,
palemu-<id> (recording.py finds its stream the same way). The device is muted there, on its
streams, so Android's own volume stays as the user set it: always ("on"), or while its window isn't
the one in front ("background": a second after the focus went, as eco mode waits; back at once).

A sound server remembers a stream's mute by its application's name and gives it to that
application's next stream, a few milliseconds after the stream appears. That is what keeps a muted
device silent when its next sound starts, and why each device's sound has a name of its own
(instance.sound_name, given by daemon/fixes.py's write_sound_rc): under one name for all, muting a
device would mute the next sound of every other. A stream still called something else (a device
started before it had its name) is left alone.

The same memory would keep a device silent after its mute is over, if no stream of it was there to
unmute at that moment: Android opens a stream when it starts playing and closes it some time after.
So that a mute of ours may still be remembered is itself remembered, in a file that outlives the
session (held), and while it is, the device's new streams are looked at as they appear (`pactl
subscribe` says when, and runs for as long as the setting isn't "off") and unmuted. After a
stream's mute is changed Android sometimes opens a new stream in its place within a second, and
that one may be given what the server remembered before the change: so after every change the
streams are looked at again, and the file goes only once a stream of the device was found playing,
left alone. A device
nothing of ours holds muted is never unmuted: one the user muted in their own mixer stays as they
left it. The other way round, a stream that appears unmuted while the device is to be silent is
muted then.
"""
import json
import logging
import os
import subprocess

from gi.repository import GLib

from .. import paths
from ..instance import Instance, sound_name

log = logging.getLogger("palemu.session")

MUTE_DELAY_MS = 1000        # clicking from window to window doesn't flap the sound
LOOK_MS = (60, 400, 1500)   # after a new stream is announced, or one's mute was changed: once the
                            # server has given a new one what it remembers (15 ms, measured), and
                            # again until things have settled (see _sound_sync)
RETRY_MS = 5000             # before watching again, when the sound server went away
PACTL_TIMEOUT_S = 5


def list_streams() -> list:
    """What plays on the user's sound server, as pactl lists it; [] if it can't be asked."""
    try:
        out = subprocess.run(["pactl", "-f", "json", "list", "sink-inputs"], capture_output=True, text=True,
                             timeout=PACTL_TIMEOUT_S, check=False).stdout
        streams = json.loads(out or "[]")
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return []
    return streams if isinstance(streams, list) else []


def device_streams(streams: list, iid: str) -> list:
    """[(index, muted, named)] of a device's streams among those listed; named: the stream goes
    by the device's own name, so muting it is no other device's business."""
    host = "palemu-" + iid.replace("_", "-")
    out = []
    for s in streams:
        props = (s.get("properties") or {}) if isinstance(s, dict) else {}
        if props.get("application.process.host") == host:
            out.append((str(s.get("index")), bool(s.get("mute")), props.get("application.name") == sound_name(iid)))
    return out


def set_mute(index: str, on: bool) -> bool:
    try:
        return subprocess.run(["pactl", "set-sink-input-mute", index, "1" if on else "0"], capture_output=True,
                              timeout=PACTL_TIMEOUT_S, check=False).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def announces_stream(text: bytes) -> bool:
    """Does `pactl subscribe` output tell of a new stream? ("Event 'new' on sink-input #57")"""
    return any(b"'new'" in line and b"sink-input" in line for line in text.splitlines())


class SoundMixin:
    """Mutes the device's streams when its setting and the window's focus say so."""

    def sound_init(self) -> None:
        self.sound_want = False         # the device is to be silent now
        self.sound_setting = "off"      # its mute setting, as last read
        self.sound_watch = None         # `pactl subscribe`, while new streams matter
        self._sound_watch_src = None
        self._sound_timer = None        # the wait after the focus went
        self._sound_looks = []          # the looks to come at streams just announced
        self._sound_warned = False      # pactl can't be run: said
        self._sound_unnamed = False     # the device's sound has no name of its own: said

    # -- whether the sound server may remember a mute of ours ---------------------------------

    def _sound_held_path(self) -> str:
        return os.path.join(paths.user_state_dir(), "muted", self.iid)

    def sound_held(self) -> bool:
        return os.path.exists(self._sound_held_path())

    def _sound_hold(self, on: bool) -> None:
        path = self._sound_held_path()
        try:
            if on:
                os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
                open(path, "w").close()
            else:
                os.remove(path)
        except FileNotFoundError:
            pass
        except OSError as e:
            log.warning("mute: %s: %s", path, e)

    # -- when ---------------------------------------------------------------------------------

    def sound_focus(self, focused: bool) -> None:
        """The window got or lost the keyboard focus (self.focused says which)."""
        if self._sound_timer:
            GLib.source_remove(self._sound_timer)
            self._sound_timer = None
        if focused:
            self.sound_apply()
        else:
            self._sound_timer = GLib.timeout_add(MUTE_DELAY_MS, self._sound_settled)

    def _sound_settled(self) -> bool:
        self._sound_timer = None
        self.sound_apply()
        return False

    def sound_apply(self) -> bool:
        """Silent or not, by the setting and the window's focus; the streams follow. (False: it
        is also a timer's callback.)"""
        try:
            setting = Instance.load(self.iid).get("mute") or "off"
        except (OSError, ValueError):
            setting = "off"
        self.sound_setting = setting
        self.sound_want = setting == "on" or (setting == "background" and not self.focused)
        self._sound_sync()
        return False

    def sound_cleanup(self) -> None:
        """The session ends: nothing is left running. The streams stay as they are: the mute goes
        with the device's setting, and the next session takes it from there (sound_held)."""
        for src in [self._sound_timer] + self._sound_looks:
            if src:
                GLib.source_remove(src)
        self._sound_timer, self._sound_looks = None, []
        self._sound_watching(False)

    def _sound_sync(self, settled: bool = True) -> bool:
        """Mute the device's streams that aren't, or unmute those a mute of ours left muted; then
        watch for new ones while they will need the same. settled: the streams there have what
        the server remembers by now (not so just after one was announced)."""
        held = self.sound_held()
        settled = settled and not self._sound_looks     # looks to come: a change was made just now
        changed = playing = False
        for index, muted, named in device_streams(list_streams(), self.iid):
            if not named:
                if self.sound_want and not self._sound_unnamed:
                    self._sound_unnamed = True
                    log.warning("mute: this device's sound has no name of its own yet: restart the device")
            elif self.sound_want:
                if not muted:
                    if not held:
                        self._sound_hold(True)      # before the mute: it is remembered from then on
                        held = True
                    changed = set_mute(index, True) or changed
            elif held and muted:
                changed = set_mute(index, False) or changed
            elif held:
                playing = True
        if held and playing and settled and not changed and not self.sound_want:
            # a stream of its plays and needed nothing: that is what the server remembers now
            self._sound_hold(False)
            held = False
        if changed:
            self._sound_look_soon(afresh=True)      # the stream that takes its place may not have got the news
        # not only while it is silent: a stream that appears just as the watch starts is missed,
        # and with "background" that would be at every change of focus
        self._sound_watching(self.sound_setting != "off" or held)
        return False

    # -- new streams ---------------------------------------------------------------------------

    def _sound_watching(self, on: bool) -> None:
        if not on:
            if self._sound_watch_src:
                GLib.source_remove(self._sound_watch_src)
                self._sound_watch_src = None
            if self.sound_watch:
                self.sound_watch.kill()
                self.sound_watch.wait()
                self.sound_watch.stdout.close()
                self.sound_watch = None
            return
        if self.sound_watch:
            return
        try:
            self.sound_watch = subprocess.Popen(["pactl", "subscribe"], stdout=subprocess.PIPE,
                                                stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as e:
            if not self._sound_warned:
                self._sound_warned = True
                log.warning("mute: pactl can't be run (%s): only the sound playing now is muted", e)
            return
        os.set_blocking(self.sound_watch.stdout.fileno(), False)
        self._sound_watch_src = GLib.io_add_watch(self.sound_watch.stdout.fileno(), GLib.IO_IN | GLib.IO_HUP,
                                                  self._sound_event)
        self._sound_look_soon()         # for a stream that appeared before pactl was listening

    def _sound_event(self, fd: int, _condition) -> bool:
        try:
            text = os.read(fd, 1 << 16)
        except BlockingIOError:
            return True
        except OSError:
            text = b""
        if not text:
            # the sound server went away (it is restarted now and then): watch again once it is back
            self._sound_watch_src = None
            self._sound_watching(False)
            GLib.timeout_add(RETRY_MS, self.sound_apply)
            return False
        if announces_stream(text):
            self._sound_look_soon()
        return True

    def _sound_look_soon(self, afresh: bool = False) -> None:
        """Have the streams looked at over the next moments; afresh: counting from now."""
        if afresh:
            for src in self._sound_looks:
                GLib.source_remove(src)
            self._sound_looks = []
        if not self._sound_looks:
            self._sound_looks = [GLib.timeout_add(ms, self._sound_look) for ms in LOOK_MS]

    def _sound_look(self) -> bool:
        """One of the looks at streams just announced: the last one finds them settled."""
        if self._sound_looks:
            self._sound_looks.pop(0)
        self._sound_sync(settled=not self._sound_looks)
        return False
