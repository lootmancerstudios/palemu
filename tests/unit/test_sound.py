# SPDX-License-Identifier: GPL-3.0-or-later
import unittest
from unittest import mock

from palemu import schema
from palemu.session import sound, window


def stream(index, host, mute=False, name=None):
    """A stream as pactl lists it; a device's goes by its own name unless another is given."""
    if name is None:
        name = "Palemu " + host[len("palemu-"):].replace("-", "_") if host.startswith("palemu-") else "Firefox"
    return {"index": index, "mute": mute,
            "properties": {"application.process.host": host, "application.name": name}}


class StreamsTest(unittest.TestCase):
    def test_a_device_s_streams_are_found_by_its_hostname(self):
        streams = [stream(4, "the-pc"), stream(57, "palemu-3"), stream(58, "palemu-3", True),
                   stream(60, "palemu-31"), {"index": 9}, "junk"]
        self.assertEqual(sound.device_streams(streams, "3"), [("57", False, True), ("58", True, True)])
        self.assertEqual(sound.device_streams(streams, "7"), [])
        self.assertEqual(sound.device_streams([stream(5, "palemu-stock-1")], "stock_1"), [("5", False, True)])
        # one from before the device had its name: found, and known not to be the device's alone
        self.assertEqual(sound.device_streams([stream(6, "palemu-3", name="Waydroid")], "3"), [("6", False, False)])

    def test_new_streams_are_told_from_other_news(self):
        self.assertTrue(sound.announces_stream(b"Event 'change' on sink #52\nEvent 'new' on sink-input #57\n"))
        for other in (b"Event 'change' on sink-input #57\n", b"Event 'remove' on sink-input #57\n",
                      b"Event 'new' on client #9\n", b"Event 'new' on source-output #3\n", b""):
            with self.subTest(other=other):
                self.assertFalse(sound.announces_stream(other))

    def test_a_sound_server_that_can_t_be_asked_has_no_streams(self):
        for result in (OSError("no pactl"), mock.Mock(stdout="not json"), mock.Mock(stdout='{"a": 1}'),
                       mock.Mock(stdout="")):
            with self.subTest(result=result), mock.patch.object(sound.subprocess, "run", side_effect=[result]):
                self.assertEqual(sound.list_streams(), [])

    def test_the_setting(self):
        check, default, _help = schema.SETTINGS["mute"]
        self.assertEqual(default, "off")
        for good in ("off", "background", "on"):
            self.assertEqual(check(good), good)
        with self.assertRaises(ValueError):
            check("quiet")


class MuteTest(unittest.TestCase):
    """A session's decisions, on a sound server of dicts that remembers as a real one does: a
    device's new stream is muted if its last one was."""

    def session(self, setting, focused=False, held=False):
        import tempfile
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        s = type("S", (window.WindowMixin, sound.SoundMixin), {"eco_apply": lambda self: None})()
        s.iid, s.focused = "3", focused
        s.sound_init()
        self.setting = setting
        self.streams = [stream(4, "the-pc"), stream(57, "palemu-3")]
        self.remembered = held          # the server's memory of "Palemu 3"
        self.watching = []
        self.timers = {}                # id -> callback, in the order they were asked for

        def add_timer(_ms, cb):
            src = max(self.timers, default=0) + 1 + len(self.watching)
            self.timers[src] = cb
            return src

        def set_mute(index, on):
            for st in self.streams:
                if str(st["index"]) == index:
                    st["mute"] = on
                    self.remembered = on
            return True

        s._sound_watching = self.watching.append
        for p in (mock.patch.object(sound.Instance, "load", lambda iid: mock.Mock(get=lambda k: self.setting)),
                  mock.patch.object(sound.paths, "user_state_dir", lambda: state.name),
                  mock.patch.object(sound, "list_streams", lambda: self.streams),
                  mock.patch.object(sound, "set_mute", set_mute),
                  mock.patch.object(sound.GLib, "timeout_add", add_timer),
                  mock.patch.object(sound.GLib, "source_remove", lambda src: self.timers.pop(src, None))):
            p.start()
            self.addCleanup(p.stop)
        if held:
            s._sound_hold(True)
        return s

    def muted(self):
        return [st["index"] for st in self.streams if st["mute"]]

    def run_timers(self):
        """Time passes: the wait after the focus went, the looks after a change."""
        for _ in range(50):
            if not self.timers:
                return
            self.timers.pop(next(iter(self.timers)))()
        self.fail("the looks never end")

    def focus(self, s, focused):
        s.window_focus(focused)
        self.run_timers()

    def new_stream(self, s, index):
        """Android opens another stream: the server gives it what it remembers, and the session,
        if it watches, looks at it."""
        self.streams = [st for st in self.streams if st["properties"]["application.process.host"] != "palemu-3"]
        self.streams.append(stream(index, "palemu-3", mute=self.remembered))
        if self.watching and self.watching[-1]:
            s._sound_look_soon()        # what pactl's news of it sets off
            self.run_timers()

    def test_off_touches_nothing(self):
        s = self.session("off")
        s.sound_apply()
        self.focus(s, True)
        self.focus(s, False)
        self.assertEqual(self.muted(), [])
        self.assertEqual(set(self.watching), {False})
        self.assertFalse(s.sound_held())

    def test_on_is_silent_whatever_the_focus(self):
        s = self.session("on")
        s.sound_apply()
        self.assertEqual(self.muted(), [57])                    # the device's stream, nobody else's
        self.assertTrue(s.sound_held())
        self.focus(s, True)
        self.assertEqual(self.muted(), [57])
        self.assertEqual(self.watching[-1], True)
        self.new_stream(s, 61)
        self.assertEqual(self.muted(), [61])                    # silent from the start: remembered

    def test_background_follows_the_window_s_focus(self):
        s = self.session("background", focused=True)
        s.sound_apply()
        self.assertEqual(self.muted(), [])
        s.window_focus(False)
        self.assertEqual(self.muted(), [])                      # not before the focus has settled
        self.run_timers()
        self.assertEqual(self.muted(), [57])
        self.assertEqual(self.watching[-1], True)
        self.focus(s, True)
        self.assertEqual(self.muted(), [])                      # back at once
        self.assertEqual(set(self.watching), {True})            # watched all along, in front too
        self.assertFalse(s.sound_held())

    def test_a_silent_device_s_next_stream_is_muted_as_it_appears(self):
        s = self.session("on")
        self.streams = []                                       # it plays nothing just now
        s.sound_apply()
        self.assertFalse(s.sound_held())
        self.assertEqual(self.watching[-1], True)
        self.new_stream(s, 61)                                  # the server remembers "playing"
        self.assertEqual(self.muted(), [61])
        self.assertTrue(s.sound_held())

    def test_a_mute_remembered_after_it_is_over_is_undone(self):
        s = self.session("on")
        s.sound_apply()
        self.streams = [stream(4, "the-pc")]                    # Android closed its stream
        self.setting = "off"
        s.sound_apply()                                         # nothing to unmute now
        self.assertTrue(s.sound_held())
        self.assertEqual(self.watching[-1], True)               # so its next stream is watched for
        self.new_stream(s, 61)
        self.assertEqual(self.muted(), [])                      # it came muted, and plays
        self.assertFalse(s.sound_held())
        self.assertEqual(self.watching[-1], False)
        self.new_stream(s, 62)
        self.assertEqual(self.muted(), [])

    def test_the_next_session_undoes_a_mute_left_by_the_last(self):
        s = self.session("off", held=True)                      # switched off while the device was stopped
        self.streams = []
        s.sound_apply()
        self.assertEqual(self.watching[-1], True)
        self.new_stream(s, 61)
        self.assertEqual(self.muted(), [])
        self.assertFalse(s.sound_held())

    def test_a_stream_not_given_its_memory_yet_does_not_end_the_watch(self):
        s = self.session("off", held=True)
        self.streams = [stream(61, "palemu-3")]                 # announced; the server hasn't muted it yet
        s._sound_sync(settled=False)
        self.assertTrue(s.sound_held())
        self.streams[0]["mute"] = True                          # now it has
        s._sound_sync(settled=True)
        self.assertEqual(self.muted(), [])
        self.assertTrue(s.sound_held())                         # unmuted: looked at again before it is over
        self.run_timers()
        self.assertFalse(s.sound_held())

    def test_the_stream_android_opens_after_a_change_may_have_the_old_state(self):
        s = self.session("on")
        s.sound_apply()
        self.run_timers()
        self.setting = "off"
        s.sound_apply()
        self.assertEqual(self.muted(), [])
        self.assertTrue(s.sound_held())
        self.streams = [stream(61, "palemu-3", mute=True)]      # in its place, muted as the old one was
        self.run_timers()
        self.assertEqual(self.muted(), [])
        self.assertFalse(s.sound_held())
        # and the other way: the device is to be silent, the new stream plays
        self.setting = "on"
        s.sound_apply()
        self.streams = [stream(62, "palemu-3")]
        self.run_timers()
        self.assertEqual(self.muted(), [62])
        self.assertTrue(s.sound_held())

    def test_a_stream_the_user_muted_stays_muted(self):
        s = self.session("off")
        self.streams.append(stream(58, "palemu-3", True))       # muted in the user's mixer
        s.sound_apply()
        self.assertEqual(self.muted(), [58])
        self.setting = "background"
        self.focus(s, False)
        self.assertEqual(self.muted(), [57, 58])
        s2 = self.session("off")                                # nothing of ours is remembered
        self.streams = [stream(58, "palemu-3", True)]
        s2.sound_apply()
        self.assertEqual(self.muted(), [58])

    def test_a_stream_under_every_device_s_name_is_left_alone(self):
        s = self.session("on")
        self.streams = [stream(57, "palemu-3", name="Waydroid")]    # started before it had its name
        with self.assertLogs("palemu.session", "WARNING") as logs:
            s.sound_apply()
            s._sound_sync()
        self.assertEqual(self.muted(), [])                      # muting it would mute the others' next sound
        self.assertEqual(len(logs.output), 1)
        self.assertIn("restart the device", logs.output[0])
        self.assertFalse(s.sound_held())

    def test_a_change_just_made_is_not_taken_for_settled(self):
        s = self.session("on")
        s.sound_apply()                                         # muted: looks to come
        self.setting = "off"
        s.sound_apply()                                         # unmuted, the looks counted afresh
        s.sound_apply()                                         # (a second ConfigChanged, say)
        self.assertTrue(s.sound_held())                         # playing, but only just: not over yet
        self.assertEqual(len(self.timers), len(sound.LOOK_MS))
        self.run_timers()
        self.assertFalse(s.sound_held())

    def test_the_setting_changed_while_it_runs(self):
        s = self.session("on")
        s.sound_apply()
        self.setting = "off"
        s.sound_apply()                                         # the daemon's ConfigChanged
        self.assertEqual(self.muted(), [])
        self.run_timers()
        self.assertFalse(s.sound_held())

    def test_the_session_s_end_leaves_the_streams_as_they_are(self):
        s = self.session("on")
        s.sound_apply()
        s.sound_cleanup()
        self.assertEqual(self.muted(), [57])                    # the device's setting still says silent
        self.assertTrue(s.sound_held())
        self.assertEqual(self.watching[-1], False)


class WatchTest(unittest.TestCase):
    def mixin(self):
        s = type("S", (sound.SoundMixin,), {})()
        s.iid, s.focused = "3", False
        s.sound_init()
        return s

    def test_pactl_missing_is_said_once_and_muting_goes_on(self):
        s = self.mixin()
        with mock.patch.object(sound.subprocess, "Popen", side_effect=OSError("no pactl")), \
                self.assertLogs("palemu.session", "WARNING") as logs:
            s._sound_watching(True)
            s._sound_watching(True)
        self.assertEqual(len(logs.output), 1)
        self.assertIsNone(s.sound_watch)

    def test_the_watch_s_start_has_the_streams_looked_at_too(self):
        s = self.mixin()
        added = []
        pactl = mock.Mock()
        pactl.stdout.fileno.return_value = 5
        with mock.patch.object(sound.subprocess, "Popen", return_value=pactl) as popen, \
                mock.patch.object(sound.os, "set_blocking"), \
                mock.patch.object(sound.GLib, "io_add_watch", return_value=3), \
                mock.patch.object(sound.GLib, "timeout_add", lambda ms, cb: added.append(ms) or 9):
            s._sound_watching(True)                             # a stream may appear before pactl listens
            s._sound_watching(True)
        self.assertEqual(popen.call_count, 1)
        self.assertEqual(added, list(sound.LOOK_MS))

    def test_a_new_stream_s_news_has_the_streams_looked_at(self):
        s = self.mixin()
        added, synced = [], []
        s._sound_sync = lambda settled=True: synced.append(settled)
        with mock.patch.object(sound.os, "read", lambda fd, n: b"Event 'new' on sink-input #57\n"), \
                mock.patch.object(sound.GLib, "timeout_add", lambda ms, cb: added.append((ms, cb)) or 9):
            self.assertTrue(s._sound_event(5, None))
            self.assertTrue(s._sound_event(5, None))            # one pair of looks for a burst of news
        self.assertEqual([ms for ms, _cb in added], list(sound.LOOK_MS))
        for _ms, cb in added:
            cb()
        self.assertEqual(synced, [False, False, True])          # only the last look finds them settled

    def test_the_sound_server_going_away_is_watched_for_again(self):
        s = self.mixin()
        added = []
        with mock.patch.object(sound.os, "read", lambda fd, n: b""), \
                mock.patch.object(sound.GLib, "timeout_add", lambda ms, cb: added.append((ms, cb)) or 9):
            self.assertFalse(s._sound_event(5, None))
        self.assertEqual(added, [(sound.RETRY_MS, s.sound_apply)])


if __name__ == "__main__":
    unittest.main()
