# SPDX-License-Identifier: GPL-3.0-or-later
import io
import os
import shutil
import struct
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock

from palemu.session import recording as R


class StreamTest(unittest.TestCase):
    def test_the_device_s_stream_by_its_host(self):
        streams = [{"index": 7, "properties": {"application.name": "Firefox"}},
                   {"index": 9, "properties": {"application.name": "Waydroid", "application.process.host": "palemu-2"}},
                   {"index": 11, "properties": {"application.name": "Waydroid", "application.process.host": "palemu-1"}}]
        self.assertEqual(R.stream_of(streams, "1"), "11")
        self.assertEqual(R.stream_of(streams, "2"), "9")
        self.assertIsNone(R.stream_of(streams, "3"))

    def test_pipewire_records_with_pw_record_pulse_with_parec(self):
        with mock.patch.object(R.shutil, "which", lambda t: "/usr/bin/" + t), \
                mock.patch.object(R, "_pipewire", lambda: True):
            cmd = R.capture_command("11")
            self.assertEqual(cmd[:3], ["pw-record", "--target", "11"])
            self.assertIn("{ stream.capture.sink=true }", cmd)
        with mock.patch.object(R.shutil, "which", lambda t: "/usr/bin/" + t), \
                mock.patch.object(R, "_pipewire", lambda: False):
            self.assertEqual(R.capture_command("11")[:2], ["parec", "--monitor-stream=11"])
        with mock.patch.object(R.shutil, "which", lambda t: None):
            self.assertIsNone(R.capture_command("11"))


class FeedTest(unittest.TestCase):
    def test_silence_at_real_time_while_nothing_plays(self):
        out = io.BytesIO()
        out.close = lambda: None
        feed = R.AudioFeed("1", out)
        with mock.patch.object(R, "find_stream", lambda iid: None):
            t0 = time.monotonic()
            feed.start()
            time.sleep(0.5)
            feed.stop.set()
            feed.join()
            took = time.monotonic() - t0
        secs = len(out.getvalue()) / R.BYTES_PER_S
        self.assertLessEqual(secs, took + 0.05)         # never ahead of the clock (a busy PC may be slower)
        self.assertGreater(secs, 0.3)                   # but it keeps up
        self.assertEqual(set(out.getvalue()), {0})
        self.assertFalse(feed.found)


class SegmentTest(unittest.TestCase):
    def test_segments_are_read_into_files_with_their_starts(self):
        with tempfile.TemporaryDirectory() as work:
            r, w = os.pipe()
            reader = R.SegmentReader("1", r, work)
            reader.start()
            for start, body in ((1000.5, b"first segment"), (1180.25, b"second")):
                os.write(w, struct.pack("<4sdQ", b"PSEG", start, len(body)) + body)
            os.close(w)
            reader.join(5)
            self.assertEqual([(os.path.basename(p), s) for p, s in reader.segments],
                             [("segment-000.mp4", 1000.5), ("segment-001.mp4", 1180.25)])
            with open(reader.segments[1][0], "rb") as f:
                self.assertEqual(f.read(), b"second")

    def test_a_bad_header_ends_it(self):
        with tempfile.TemporaryDirectory() as work:
            r, w = os.pipe()
            reader = R.SegmentReader("1", r, work)
            reader.start()
            os.write(w, struct.pack("<4sdQ", b"EVIL", 1.0, 3) + b"abc")
            os.close(w)
            reader.join(5)
            self.assertEqual(reader.segments, [])

    def test_each_segment_gets_its_slice_of_the_sound(self):
        cmd = R.segment_command("seg.mp4", "audio.raw", 182.5, 179.9, "part.mp4")
        self.assertEqual(cmd[cmd.index("-ss") + 1], "182.500")
        self.assertEqual(cmd[cmd.index("-t") + 1], "179.900")
        self.assertLess(cmd.index("-ss"), cmd.index("audio.raw"))          # seeks the sound, not the picture


    def test_its_end_is_told_with_why(self):
        with tempfile.TemporaryDirectory() as work:
            r, w = os.pipe()
            ended = threading.Event()
            reader = R.SegmentReader("1", r, work, ended.set)
            reader.start()
            os.write(w, struct.pack("<4sdQ", b"PSEG", 1.0, 100) + b"cut off")
            self.assertFalse(ended.wait(0.1))
            os.close(w)
            self.assertTrue(ended.wait(5))
            reader.join(5)
            self.assertEqual(reader.segments, [])
            self.assertIn("whole", reader.error)


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "needs ffmpeg")
class JoinTest(unittest.TestCase):
    """The segments and the sound put together by ffmpeg itself."""

    def setUp(self):
        self.work = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.work, True)
        self.path = os.path.join(self.work, "out.mp4")

    def segment(self, i, seconds):
        path = os.path.join(self.work, "segment-{:03d}.mp4".format(i))
        subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
                        "testsrc=size=320x240:rate=10:duration={}".format(seconds), path], check=True)
        return path

    def sound(self, seconds):
        path = os.path.join(self.work, "audio.raw")
        with open(path, "wb") as f:
            f.write(b"\x10\x20" * int(seconds * R.RATE * R.CHANNELS))
        return path

    def streams(self):
        out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,duration", "-of",
                              "csv=p=0", self.path], capture_output=True, text=True, check=True).stdout
        return {k: float(v) for k, v in (line.split(",")[:2] for line in out.split())}

    def assemble(self, sound, *segments):
        return R._assemble(list(segments), self.sound(sound), 100.0, self.work, self.path)

    def test_sound_that_ended_early_doesn_t_cut_the_picture(self):
        self.assertEqual(self.assemble(1, (self.segment(0, 3), 100.0), (self.segment(1, 2), 103.0)), (True, ""))
        for kind, seconds in self.streams().items():
            self.assertAlmostEqual(seconds, 5, delta=0.3, msg=kind)

    def test_no_sound_at_all(self):
        self.assertEqual(self.assemble(0, (self.segment(0, 2), 110.0)), (True, ""))
        self.assertEqual(set(self.streams()), {"audio", "video"})
        self.assertAlmostEqual(self.streams()["video"], 2, delta=0.2)

    def test_a_joined_file_that_is_too_short_doesn_t_count(self):
        segment = self.segment(0, 2)
        real = R.segment_command
        with mock.patch.object(R, "segment_command",
                               lambda *a: real(*a)[:-1] + ["-t", "0.8", real(*a)[-1]]):
            ok, err = self.assemble(2, (segment, 100.0))
        self.assertFalse(ok)
        self.assertIn(self.path, err)

    def test_a_segment_that_can_t_be_read_isn_t_left_out_silently(self):
        broken = os.path.join(self.work, "segment-001.mp4")
        with open(broken, "wb") as f:
            f.write(os.urandom(20000))
        self.assertFalse(self.assemble(2, (self.segment(0, 1), 100.0), (broken, 101.0))[0])

    def test_a_segment_stopped_as_it_began_has_nothing_to_lose(self):
        empty = os.path.join(self.work, "segment-001.mp4")
        open(empty, "wb").close()
        self.assertEqual(self.assemble(2, (self.segment(0, 1), 100.0), (empty, 101.0)), (True, ""))


class EndedTest(unittest.TestCase):
    """A recording that ends by itself (Android restarted) is saved, once."""

    def setUp(self):
        self.me = type("Me", (R.RecordingMixin,), {})()
        self.me.iid, self.me.daemon, self.lines = "1", mock.Mock(), []
        self.me._recording_line = self.lines.append
        self.work = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.work, True)
        self.rec = {"video": mock.Mock(segments=[("s", 0.0)], error=""), "audio": mock.Mock(started=0.0, found=True),
                    "work": self.work, "path": "/v/out.mp4", "since": 0}
        self.me.rec = self.rec
        for patch in (mock.patch.object(R, "_assemble", return_value=(True, "")),
                      mock.patch("palemu.session.notices.notify")):
            mocked = patch.start()
            self.addCleanup(patch.stop)
        self.notify = mocked

    def test_saved_and_told_and_no_longer_shown(self):
        with self.assertLogs(R.log, "WARNING"):
            self.assertFalse(self.me._recording_ended(self.rec))
        self.assertIsNone(self.me.rec)
        self.assertEqual(self.lines, ["rec 0\n"])
        self.me.daemon.call.assert_not_called()             # it isn't recording any more
        summary, body = self.notify.call_args.args[:2]
        self.assertIn("ended", summary)
        self.assertIn("/v/out.mp4", body)

    def test_after_the_user_s_stop_there_is_nothing_to_do(self):
        self.me.stop_recording()
        self.me.rec = later = dict(self.rec)                # and another one was started
        self.me._recording_ended(self.rec)
        self.assertIs(self.me.rec, later)
        self.notify.assert_called_once_with("Recording saved", "/v/out.mp4")

    def test_a_join_that_fails_oddly_keeps_the_pieces(self):
        with mock.patch.object(R, "_assemble", side_effect=OSError("No space left on device")), \
                self.assertLogs(R.log, "WARNING"):
            self.me.stop_recording()
        self.assertTrue(os.path.isdir(self.work))
        self.assertIn(self.work, self.notify.call_args.args[1])


class StopTest(unittest.TestCase):
    def test_a_paused_device_finishes_its_last_segment(self):
        """Its window closed paused it: screenrecord can only finish its file awake."""
        import subprocess
        from palemu.daemon import container, streams, util
        p = mock.Mock()
        p.wait.return_value = 0
        calls = []

        def slow_pkill(*a, **kw):           # lxc-attach into a device that answers late
            calls.append("finish")
            raise subprocess.TimeoutExpired("pkill", 10)
        with mock.patch.object(util, "lxc_state", return_value="FROZEN"), \
                mock.patch.object(container, "unfreeze", lambda i: calls.append("wake")), \
                mock.patch.object(container, "freeze", lambda i: calls.append("pause")), \
                mock.patch.object(streams.subprocess, "run", side_effect=slow_pkill):
            streams._finish_segment(mock.Mock(id="2"), ["lxc-attach"], p)
        self.assertEqual(calls, ["wake", "finish", "pause"])
        p.wait.assert_called_once()                     # a slow pkill doesn't lose the segment

    def test_what_couldn_t_be_joined_is_kept(self):
        work = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, work, True)
        seg = os.path.join(work, "segment-000.mp4")
        open(seg, "wb").close()
        rec = {"video": mock.Mock(segments=[(seg, 0.0)]), "audio": mock.Mock(started=0.0, found=True),
               "work": work, "path": os.path.join(work, "out.mp4"), "since": 0}
        me = mock.Mock(rec=rec)
        with mock.patch.object(R, "_assemble", return_value=(False, "No space left on device")), \
                mock.patch("palemu.session.notices.notify") as notify:
            R.RecordingMixin.stop_recording(me)
        self.assertTrue(os.path.exists(seg))
        self.assertIn(work, notify.call_args.args[1])


class SavedFileTest(unittest.TestCase):
    """Screenshots and recordings go in a folder of the device's own, under the desktop's Pictures
    or Videos."""

    def test_the_device_s_folder_and_a_dated_name(self):
        from palemu.session import media
        base = tempfile.TemporaryDirectory()
        self.addCleanup(base.cleanup)
        with mock.patch.object(media.GLib, "get_user_special_dir", lambda d: base.name), \
                mock.patch.object(media.time, "strftime", lambda fmt: "20261204-101500"):
            path = media.new_file(media.GLib.UserDirectory.DIRECTORY_VIDEOS, "~/Videos", "Game / 2", "3",
                                  "Recording", "mp4")
            self.assertEqual(path, os.path.join(base.name, "Palemu", "Game _ 2", "Recording_20261204-101500.mp4"))
            self.assertTrue(os.path.isdir(os.path.dirname(path)))
            self.assertEqual(os.path.dirname(media.new_file(None, "~/Pictures", "..", "3", "Screenshot", "png")),
                             os.path.join(base.name, "Palemu", "Instance 3"))      # a name with nothing left

    def test_without_the_desktop_s_folder(self):
        from palemu.session import media
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        with mock.patch.object(media.GLib, "get_user_special_dir", lambda d: None), \
                mock.patch.dict(os.environ, {"HOME": home.name}):
            path = media.new_file(None, "~/Pictures", "Pixel", "1", "Screenshot", "png")
        self.assertTrue(path.startswith(os.path.join(home.name, "Pictures", "Palemu", "Pixel", "Screenshot_")))


if __name__ == "__main__":
    unittest.main()
