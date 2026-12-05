# SPDX-License-Identifier: GPL-3.0-or-later
"""Screen recording, with the device's sound: the toolbar's record button, `palemu record`.

The picture is Android's own screenrecord, streamed by the daemon as raw H.264 into a pipe
(RecordScreen). The sound is the device's stream on the user's sound server: Android is a
PulseAudio/PipeWire client whose host is the container's hostname, palemu-<id>, so its stream is
found by that and recorded (pw-record on PipeWire, parec on PulseAudio).

While recording, each goes to a file of its own beside the recording, so neither ever waits on the
other: the picture through ffmpeg into Matroska, its frames timed as they arrive (screenrecord sends
one only when something changes), the sound as raw samples on a clock of its own (what the stream
gives, silence while Android plays nothing). Each one's start is noted; at the end ffmpeg puts the
two together, the picture shifted by the difference, into
~/Videos/Palemu/<device>/Recording_<date>.mp4.
"""
import json
import os
import struct
import shutil
import subprocess
import tempfile
import threading
import time
from typing import Optional

import dbus
from gi.repository import GLib

from ..instance import Instance
from . import media

RATE, CHANNELS, SAMPLE_BYTES = 48000, 2, 2
BYTES_PER_S = RATE * CHANNELS * SAMPLE_BYTES
FEED_STEP_S = 0.02
FIND_EVERY_S = 1.0
GAP_S = 0.15                # the stream silent this long (or gone): silence fills in
AHEAD_S = 0.25              # the stream's samples past real time by more than this are dropped
STOP_TIMEOUT_S = 30
CHUNK = 1 << 16
SEGMENT_MAX = 4 << 30       # bytes: three minutes of screen are far less


# -- finding and recording the device's sound -------------------------------------------------

def find_stream(iid: str) -> Optional[str]:
    """The device's stream on the user's sound server (its index), or None while it plays nothing."""
    try:
        out = subprocess.run(["pactl", "-f", "json", "list", "sink-inputs"], capture_output=True, text=True,
                             timeout=5, check=False).stdout
        streams = json.loads(out or "[]")
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    return stream_of(streams, iid)


def stream_of(streams: list, iid: str) -> Optional[str]:
    host = "palemu-" + iid.replace("_", "-")
    for s in streams:
        props = s.get("properties") or {}
        if props.get("application.process.host") == host:
            return str(s.get("index"))
    return None


def capture_command(idx: str) -> Optional[list]:
    """What records the device's stream: pw-record on PipeWire (pipewire-pulse's monitor of a
    single stream gives silence), parec on PulseAudio; None without either."""
    if shutil.which("pw-record") and _pipewire():
        return ["pw-record", "--target", idx, "-P", "{ stream.capture.sink=true }", "--format", "s16",
                "--rate", str(RATE), "--channels", str(CHANNELS), "--latency", "20ms", "--raw", "-"]
    if shutil.which("parec"):
        return ["parec", "--monitor-stream=" + idx, "--format=s16le", "--rate={}".format(RATE),
                "--channels={}".format(CHANNELS), "--raw", "--latency-msec=20"]
    return None


def _pipewire() -> bool:
    try:
        out = subprocess.run(["pactl", "info"], capture_output=True, text=True, timeout=5, check=False).stdout
    except (OSError, subprocess.TimeoutExpired):
        return False
    return "PipeWire" in out


class AudioFeed(threading.Thread):
    """The device's sound into out at real time: the stream's samples, silence where it has none."""

    def __init__(self, iid: str, out):
        super().__init__(daemon=True, name="record-audio-" + iid)
        self.iid, self.out = iid, out
        self.stop = threading.Event()
        self.capture = None
        self.found = False          # the stream was there at some point (for the notice)
        self.started = time.time()  # the first sample's time (epoch)
        self.last_data = 0.0

    def run(self) -> None:
        start, written, next_find = time.monotonic(), 0, 0.0
        self.started = time.time()
        try:
            while not self.stop.is_set():
                now = time.monotonic()
                if self.capture is None and now >= next_find:
                    self._open()
                    next_find = now + FIND_EVERY_S
                due = int((now - start) * BYTES_PER_S) & ~3
                written += self._from_stream(due + int(AHEAD_S * BYTES_PER_S) - written)
                if now - self.last_data > GAP_S and written < due:
                    self.out.write(bytes(due - written))         # nothing playing: silence
                    written = due
                self.stop.wait(FEED_STEP_S)
        finally:
            self._close()
            self.out.close()

    def _open(self) -> None:
        idx = find_stream(self.iid)
        cmd = capture_command(idx) if idx is not None else None
        if cmd is None:
            return
        self.capture = subprocess.Popen(cmd, stdout=subprocess.PIPE, stdin=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL)
        os.set_blocking(self.capture.stdout.fileno(), False)
        self.found = True

    def _from_stream(self, room: int) -> int:
        """The stream's samples that came, up to room bytes (beyond: dropped, never ahead of time)."""
        if self.capture is None:
            return 0
        n = 0
        while True:
            try:
                data = os.read(self.capture.stdout.fileno(), CHUNK)
            except BlockingIOError:
                return n
            if not data:                # the stream ended: look for the next one
                self._close()
                return n
            self.last_data = time.monotonic()
            data = data[:max(0, min(len(data), room - n)) & ~3]
            if data:
                self.out.write(data)
                n += len(data)

    def _close(self) -> None:
        if self.capture:
            self.capture.kill()
            self.capture.wait()
            self.capture.stdout.close()
            self.capture = None


class SegmentReader(threading.Thread):
    """The daemon's MP4 segments (each behind a header: b"PSEG", start epoch, size) into files."""

    HEADER = struct.Struct("<4sdQ")

    def __init__(self, iid: str, src: int, work: str):
        super().__init__(daemon=True, name="record-video-" + iid)
        self.src, self.work = src, work
        self.segments = []          # [(path, start epoch)]

    def run(self) -> None:
        try:
            while True:
                head = self._read(self.HEADER.size)
                if len(head) < self.HEADER.size:
                    return
                magic, start, size = self.HEADER.unpack(head)
                if magic != b"PSEG" or size > SEGMENT_MAX:
                    return
                path = os.path.join(self.work, "segment-{:03d}.mp4".format(len(self.segments)))
                with open(path, "wb") as f:
                    left = size
                    while left:
                        data = os.read(self.src, min(CHUNK, left))
                        if not data:
                            return
                        f.write(data)
                        left -= len(data)
                self.segments.append((path, start))
        except OSError:
            return
        finally:
            os.close(self.src)

    def _read(self, n: int) -> bytes:
        out = b""
        while len(out) < n:
            data = os.read(self.src, n - len(out))
            if not data:
                break
            out += data
        return out


def duration(path: str) -> float:
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
                             capture_output=True, text=True, timeout=60, check=False).stdout
        return float(out.strip())
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return 0.0


def segment_command(video: str, audio: str, at: float, seconds: float, path: str) -> list:
    """One segment's picture with the sound from `at` seconds into the recording, as AAC."""
    return ["ffmpeg", "-loglevel", "error", "-y", "-nostdin", "-i", video,
            "-ss", "{:.3f}".format(max(0.0, at)), "-t", "{:.3f}".format(seconds),
            "-f", "s16le", "-ar", str(RATE), "-ac", str(CHANNELS), "-i", audio,
            "-map", "0:v", "-map", "1:a", "-c:v", "copy", "-c:a", "aac", "-b:a", "160k", "-shortest", path]


def concat_command(listing: str, path: str) -> list:
    return ["ffmpeg", "-loglevel", "error", "-y", "-nostdin", "-f", "concat", "-safe", "0", "-i", listing,
            "-c", "copy", "-movflags", "+faststart", path]


# -- the session's side -----------------------------------------------------------------------

class RecordingMixin:
    """One recording at a time per device."""

    def recording_init(self) -> None:
        self.rec = None             # {"video", "audio", "src", "work", "path", "since"} while recording

    def toggle_recording(self) -> None:
        if self.rec:
            self.stop_recording()
        else:
            self.start_recording()

    def start_recording(self) -> None:
        from .notices import notify
        if not shutil.which("ffmpeg"):
            notify("Recording needs ffmpeg", "Install ffmpeg (setup.sh adds it) and try again.",
                   "dialog-warning-symbolic")
            return
        name = Instance.load(self.iid).name
        path = media.new_file(GLib.UserDirectory.DIRECTORY_VIDEOS, "~/Videos", name, self.iid, "Recording", "mp4")
        work = tempfile.mkdtemp(prefix=".recording-", dir=os.path.dirname(path))
        src, sink = os.pipe()
        try:
            self.daemon.call("RecordScreen", self.iid, dbus.types.UnixFd(sink), timeout=30)
        except Exception as e:  # noqa: BLE001  the daemon's message says why
            os.close(src)
            os.close(sink)
            shutil.rmtree(work, ignore_errors=True)
            notify("Couldn't record", str(e), "dialog-error-symbolic")
            return
        os.close(sink)
        video = SegmentReader(self.iid, src, work)
        audio = AudioFeed(self.iid, open(os.path.join(work, "audio.raw"), "wb"))
        video.start()
        audio.start()
        self.rec = {"video": video, "audio": audio, "work": work, "path": path, "since": time.time()}
        self._recording_line("rec {}\n".format(int(self.rec["since"])))

    def stop_recording(self) -> None:
        """The daemon finishes the last segment; each segment gets its slice of the sound, and
        they are joined into the recording."""
        from .notices import notify
        rec, self.rec = self.rec, None
        if not rec:
            return
        self._recording_line("rec 0\n")
        try:
            self.daemon.call("StopRecording", self.iid, timeout=30)
        except Exception:  # noqa: BLE001  the device stopped: its segments are in already
            pass
        rec["video"].join(timeout=STOP_TIMEOUT_S)
        rec["audio"].stop.set()
        rec["audio"].join(timeout=5)
        ok, err = False, ""
        try:
            ok, err = _assemble(rec["video"].segments, os.path.join(rec["work"], "audio.raw"),
                                rec["audio"].started, rec["work"], rec["path"])
        finally:
            # what was recorded stays where it is when it couldn't be joined (a full disk): the
            # only copy of it
            if ok or not rec["video"].segments:
                shutil.rmtree(rec["work"], ignore_errors=True)
        if ok:
            note = "" if rec["audio"].found else " (no sound: the device played none)"
            notify("Recording saved" + note, rec["path"])
        elif rec["video"].segments:
            notify("The recording failed", "{}. What was recorded is kept in {}".format(
                err or "it couldn't be put together", rec["work"]), "dialog-error-symbolic")
        else:
            notify("The recording failed", err or "nothing was recorded", "dialog-error-symbolic")

    def _recording_line(self, line: str) -> None:
        """The window shows "● REC 0:42" while recording (proxy/fpscount.py's rec_status)."""
        try:
            os.write(self.rotation_w, line.encode())
        except (OSError, AttributeError):
            pass


def _assemble(segments: list, audio: str, audio_start: float, work: str, path: str) -> tuple:
    """(ok, error): each segment with its sound, then all of them, into path."""
    parts = []
    for i, (video, start) in enumerate(segments):
        seconds = duration(video)
        if seconds <= 0:
            continue
        part = os.path.join(work, "part-{:03d}.mp4".format(i))
        r = subprocess.run(segment_command(video, audio, start - audio_start, seconds, part),
                           capture_output=True, timeout=600, check=False)
        if r.returncode != 0:
            return False, r.stderr.decode("utf-8", "replace")[-300:]
        parts.append(part)
    if not parts:
        return False, "nothing was recorded"
    listing = os.path.join(work, "parts.txt")
    with open(listing, "w") as f:
        f.writelines("file '{}'\n".format(p.replace("'", "'\\''")) for p in parts)
    r = subprocess.run(concat_command(listing, path), capture_output=True, timeout=600, check=False)
    return r.returncode == 0, r.stderr.decode("utf-8", "replace")[-300:]
