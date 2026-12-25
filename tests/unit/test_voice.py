# SPDX-License-Identifier: GPL-3.0-or-later
"""Voice typing (palemu/voice): the download, the choices, the sound and the worker."""
import array
import base64
import io
import json
import math
import os
import tarfile
import tempfile
import threading
import time
import unittest
from unittest import mock

from palemu import fetch
from palemu.voice import audio, config, pack, worker


def tone(seconds: float, level: float) -> array.array:
    n = int(seconds * audio.RATE)
    return array.array("f", (level * math.sin(i / 8) for i in range(n)))


class XdgCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = mock.patch.dict(os.environ, {"XDG_DATA_HOME": os.path.join(self.tmp.name, "data"),
                                           "XDG_CONFIG_HOME": os.path.join(self.tmp.name, "config")})
        env.start()
        self.addCleanup(env.stop)


class PackTest(XdgCase):
    def fake_download(self, url, sha, dest, what, progress=None, cancel=None, **_kw):
        if url == pack.NATIVE[0]:
            with tarfile.open(dest, "w:gz") as t:
                data = b"\x7fELF"
                info = tarfile.TarInfo(pack.NATIVE_TOP + "/" + pack.LIBRARY)
                info.size = len(data)
                t.addfile(info, io.BytesIO(data))
        else:
            with open(dest, "wb") as f:
                f.write(b"gguf")
        if progress:
            progress(10, 10)
        self.fetched.append(url)
        return dest

    def install(self, name="medium", progress=None):
        self.fetched = []
        with mock.patch.object(pack.fetch, "download", self.fake_download):
            pack.install(name, progress)

    def test_install_puts_library_and_model_in_place(self):
        self.assertFalse(pack.installed("medium"))
        seen = []
        self.install(progress=lambda done, total: seen.append((done, total)))
        self.assertTrue(pack.installed("medium"))
        self.assertFalse(pack.installed("small"))
        self.assertEqual(self.fetched, [pack.NATIVE[0], pack.MODELS["medium"][0]])
        total = pack.NATIVE[2] + pack.MODELS["medium"][2]
        self.assertEqual(seen, [(10, total), (pack.NATIVE[2] + 10, total)])
        self.assertFalse(any(n.endswith(".tar.gz") for n in os.listdir(pack.root())))

    def test_a_second_model_reuses_the_library(self):
        self.install("medium")
        self.assertEqual(pack.size("small"), pack.MODELS["small"][2])
        self.install("small")
        self.assertEqual(self.fetched, [pack.MODELS["small"][0]])
        self.assertTrue(pack.installed("medium") and pack.installed("small"))

    def test_old_pins_are_removed(self):
        os.makedirs(pack.root())
        os.makedirs(os.path.join(pack.root(), "native-000000000000"))
        open(os.path.join(pack.root(), "medium-000000000000.gguf"), "w").close()
        self.install()
        self.assertEqual(sorted(os.listdir(pack.root())),
                         sorted([os.path.basename(pack.native_dir()), os.path.basename(pack.model_path("medium"))]))

    def test_remove_takes_everything(self):
        self.install()
        self.assertGreater(pack.used_bytes(), 0)
        pack.remove()
        self.assertFalse(os.path.exists(pack.root()))
        self.assertFalse(pack.installed("medium"))

    def test_cancel_is_passed_on(self):
        cancel = threading.Event()

        def refuse(url, sha, dest, what, progress=None, cancel=None):
            raise fetch.Cancelled("cancelled")
        with mock.patch.object(pack.fetch, "download", refuse):
            with self.assertRaises(fetch.Cancelled):
                pack.install("medium", cancel=cancel)
        self.assertFalse(pack.installed("medium"))


class ConfigTest(XdgCase):
    def test_defaults(self):
        self.assertEqual(config.load(), config.DEFAULTS)

    def test_saved_choices_come_back(self):
        config.save(model="small", enter=True, mic="alsa_input.usb-mic", look="orb")
        self.assertEqual(config.load()["look"], "orb")
        cfg = config.load()
        self.assertEqual((cfg["model"], cfg["enter"], cfg["mic"], cfg["sync"]), ("small", True, "alsa_input.usb-mic", False))

    def test_odd_values_are_defaults(self):
        os.makedirs(os.path.dirname(config.path()))
        with open(config.path(), "w") as f:
            json.dump({"on": "yes", "model": "huge", "mic": "a\nb", "enter": 1}, f)
        self.assertEqual(config.load(), config.DEFAULTS)

    def test_unknown_choice_is_refused(self):
        with self.assertRaises(KeyError):
            config.save(colour="red")


class AudioTest(unittest.TestCase):
    def test_silence_is_not_speech(self):
        self.assertIsNone(audio.speech(array.array("f", bytes(4 * audio.RATE))))
        self.assertIsNone(audio.speech(tone(1, 0.005)))         # a quiet room

    def test_speech_is_cut_out_with_some_quiet_around_it(self):
        clip = array.array("f", bytes(4 * audio.RATE)) + tone(1, 0.3) + array.array("f", bytes(4 * 2 * audio.RATE))
        out = audio.speech(clip)
        pad = audio.PAD_FRAMES * audio.FRAME
        self.assertEqual(len(out), audio.RATE + 2 * pad)

    def test_samples_become_floats(self):
        raw = array.array("h", [0, 16384, -32768]).tobytes() + b"\x01"       # an odd byte is dropped
        self.assertEqual(list(audio.to_float(raw)), [0.0, 0.5, -1.0])

    def test_level(self):
        self.assertEqual(audio.level(b""), 0.0)
        self.assertEqual(audio.level(bytes(3200)), 0.0)
        loud = array.array("h", [20000, -20000] * 800).tobytes()
        self.assertEqual(audio.level(loud), 1.0)
        quiet = array.array("h", [100, -100] * 800).tobytes()        # about -50 dBFS
        self.assertLess(audio.level(quiet), 0.2)

    def test_recorder(self):
        with mock.patch.object(audio.shutil, "which", lambda p: p == "parec"):
            cmd = audio.recorder_command("usb-mic")
            self.assertEqual((cmd[0], cmd[-1]), ("parec", "--device=usb-mic"))
            self.assertIn("--rate=16000", cmd)
            self.assertNotIn("--device", " ".join(audio.recorder_command(None)))
        with mock.patch.object(audio.shutil, "which", lambda p: p == "pw-record"):
            cmd = audio.recorder_command("usb-mic")
            self.assertEqual((cmd[0], cmd[-3:]), ("pw-record", ["--target", "usb-mic", "-"]))
        with mock.patch.object(audio.shutil, "which", lambda p: None):
            self.assertIsNone(audio.recorder_command(None))


class FakeEngine:
    def __init__(self, lib_dir, model):
        self.model, self.closed, self.heard = model, False, []

    def transcribe(self, pcm):
        self.heard.append(len(pcm))
        return "hello there"

    def close(self):
        self.closed = True


class WorkerTest(XdgCase):
    def setUp(self):
        super().setUp()
        os.makedirs(pack.native_dir())
        open(os.path.join(pack.native_dir(), pack.LIBRARY), "w").close()
        open(pack.model_path("medium"), "w").close()
        self.out = io.StringIO()
        self.w = worker.Worker(out=self.out, engine_factory=FakeEngine)
        self.addCleanup(self.w.close)

    def said(self, levels=False):
        msgs = [json.loads(line) for line in self.out.getvalue().splitlines()]
        return [m for m in msgs if levels or "level" not in m]

    def record(self, clip: array.array, cmd=None):
        raw = array.array("h", (int(s * 32767) for s in clip)).tobytes()
        path = os.path.join(self.tmp.name, "clip.raw")
        with open(path, "wb") as f:
            f.write(raw)
        rec = cmd or ["sh", "-c", 'cat "$0"; sleep 30', path]
        with mock.patch.object(worker.audio, "recorder_command", lambda mic: rec):
            self.w.handle(json.dumps({"start": {"model": "medium", "mic": None}}))
        deadline = time.monotonic() + 5
        while len(self.w.sound) < len(raw) and time.monotonic() < deadline:
            time.sleep(0.01)

    def test_speech_is_typed(self):
        self.record(tone(1, 0.3))
        self.w.handle('{"stop": true}')
        self.assertEqual(self.said()[-1], {"final": "hello there"})
        self.assertIsNone(self.w.recorder)

    def test_the_voice_s_level_is_told(self):
        self.record(tone(1, 0.3))
        self.w.handle('{"cancel": true}')
        levels = [m["level"] for m in self.said(levels=True) if "level" in m]
        self.assertTrue(levels and all(0.5 < v <= 1 for v in levels))

    def test_silence_types_nothing(self):
        self.record(array.array("f", bytes(4 * audio.RATE)))
        self.w.handle('{"stop": true}')
        self.assertEqual(self.said(), [{"final": ""}])
        self.assertEqual(self.w.engine.heard, [])

    def test_cancel_types_nothing(self):
        self.record(tone(1, 0.3))
        self.w.handle('{"cancel": true}')
        self.assertEqual(self.said()[-1], {"cancelled": True})
        self.assertEqual(self.w.sound, bytearray())

    def test_partial_words_while_held(self):
        with mock.patch.object(worker, "PREVIEW_S", 0.1):
            self.record(tone(1, 0.3))
            deadline = time.monotonic() + 5
            while not self.said() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.w.handle('{"cancel": true}')
        self.assertEqual(self.said()[0], {"partial": "hello there"})

    def test_not_set_up(self):
        pack.remove()
        self.w.handle(json.dumps({"start": {"model": "medium", "mic": None}}))
        self.assertEqual(self.said(), [{"error": "voice typing isn't set up"}])
        self.assertFalse(self.w.recording.is_set())

    def test_stop_without_start_and_junk_are_ignored(self):
        for line in ('{"stop": true}', "junk", "[1]", '{"start": 3}'):
            self.w.handle(line)
        self.assertEqual(self.said(), [])

    def test_no_recorder(self):
        with mock.patch.object(worker.audio, "recorder_command", lambda mic: None):
            self.w.handle(json.dumps({"start": {"model": "medium", "mic": None}}))
        self.assertIn("no recorder", self.said()[0]["error"])


class ClientTest(XdgCase):
    def run_worker(self, script):
        """What the client passes on from a worker that runs script, after one press."""
        import subprocess
        import sys
        from palemu.voice import client
        got = []
        c = client.WorkerClient(got.append, popen=lambda _cmd, **kw: subprocess.Popen(
            [sys.executable, "-c", script], **kw))
        c.start(dict(config.DEFAULTS))
        proc = c.proc
        proc.wait(10)
        for t in threading.enumerate():
            if t.name == "voice-client":
                t.join(5)
        proc.stdin.close()
        proc.stdout.close()
        return got

    def test_a_crash_while_an_answer_is_due_is_told(self):
        self.assertEqual(self.run_worker("input()"), [{"error": "voice typing stopped unexpectedly"}])

    def test_going_away_after_the_answer_is_not(self):
        self.assertEqual(self.run_worker("input(); print('{\"final\": \"hi\"}')"), [{"final": "hi"}])


class CommandLineTest(XdgCase):
    def test_type_sends_one_line(self):
        from palemu.cli import voice as cv
        sent = []
        with mock.patch.object(cv, "send_control", lambda iid, line: sent.append((iid, line))):
            cv.cmd_type(mock.Mock(id="4", text=["gg", "olá"], enter=True))
        self.assertEqual(sent, [("4", "type Z2cgb2zDoQ== 1")])

    def test_type_refuses_too_much(self):
        from palemu.cli import voice as cv
        with self.assertRaises(SystemExit):
            cv.cmd_type(mock.Mock(id="4", text=["x" * 5000], enter=False))

    def test_switch_and_status(self):
        from palemu.cli import voice as cv
        with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            cv.cmd_voice(mock.Mock(action="off", model=None))
            cv.cmd_voice(mock.Mock(action="status", model=None))
        self.assertFalse(config.load()["on"])
        self.assertIn("palemu voice setup", out.getvalue())

    def test_look(self):
        from palemu.cli import voice as cv
        with mock.patch("sys.stdout", new_callable=io.StringIO):
            cv.cmd_voice(mock.Mock(action="look", model="glow"))
        self.assertEqual(config.load()["look"], "glow")
        with self.assertRaises(SystemExit):
            cv.cmd_voice(mock.Mock(action="look", model="medium"))
        with self.assertRaises(SystemExit):
            cv.cmd_voice(mock.Mock(action="setup", model="orb"))

    def test_parser(self):
        from palemu.cli import parser
        o = parser().parse_args(["voice", "setup", "small"])
        self.assertEqual((o.action, o.model), ("setup", "small"))

    def test_type_takes_text_as_it_is_written(self):
        from palemu.cli import parser
        from palemu.cli import voice as cv
        for words, typed, enter in ((["hello", "there", "--enter"], "hello there", "1"),
                                    (["--enter", "gg"], "gg", "1"), (["-x"], "-x", "0"),
                                    (["-5 or --less"], "-5 or --less", "0"),
                                    (["--", "-x", "--enter"], "-x", "1")):
            with self.subTest(words=words), mock.patch.object(cv, "send_control") as send:
                o = parser().parse_args(["type", "2"] + words)
                o.fn(o)
                iid, line = send.call_args.args
                _type, data, enter_sent = line.split()
                self.assertEqual((iid, base64.b64decode(data).decode(), enter_sent), ("2", typed, enter))
        for words in ([], ["--enter"]):
            with self.subTest(words=words), self.assertRaises(SystemExit):
                o = parser().parse_args(["type", "2"] + words)
                o.fn(o)


if __name__ == "__main__":
    unittest.main()
