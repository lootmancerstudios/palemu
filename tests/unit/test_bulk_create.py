# SPDX-License-Identifier: GPL-3.0-or-later
"""Several devices made in one go: their names, `palemu create/clone --count`, and the app."""
import contextlib
import io
import unittest
from unittest import mock

from palemu import catalog, cli, schema
from palemu.cli import instances
from palemu.client import DaemonError

try:
    from palemu.gui import dialogs              # first: it says which GTK and libadwaita
    from palemu.gui import actions
    from gi.repository import Gdk, Gtk
    # GTK 4.20 and newer start without a screen too: a widget made then crashes
    DISPLAY = Gtk.init_check() and Gdk.Display.get_default() is not None
except (ImportError, ValueError):     # no GTK 4 / libadwaita typelibs (CI)
    actions = None
    DISPLAY = False


class NamesTest(unittest.TestCase):
    def test_one_keeps_its_name_and_none_stay_unnamed(self):
        self.assertEqual(schema.numbered_names("Farm", 1), ["Farm"])
        self.assertEqual(schema.numbered_names("Farm", 1, ["Farm"]), ["Farm"])      # as it always could
        self.assertEqual(schema.numbered_names(None, 3), [None, None, None])
        self.assertEqual(schema.numbered_names("", 2), [None, None])

    def test_several_are_numbered_past_the_names_in_use(self):
        self.assertEqual(schema.numbered_names("Farm", 3), ["Farm 1", "Farm 2", "Farm 3"])
        self.assertEqual(schema.numbered_names(" Farm ", 3, ["farm 2", "Other"]), ["Farm 1", "Farm 3", "Farm 4"])

    def test_a_name_that_would_be_too_long_is_refused(self):
        self.assertEqual(len(schema.numbered_names("x" * 62, 2)[0]), 64)
        with self.assertRaises(ValueError):
            schema.numbered_names("x" * 63, 2)


class FakeDaemon:
    def __init__(self, items=(), fail_at=None):
        self.items = [dict(i) for i in items]
        self.created, self.fail_at = [], fail_at

    def list(self):
        return self.items

    def get(self, iid):
        return next(i for i in self.items if i["id"] == iid)

    def create(self, opts):
        if self.fail_at is not None and len(self.created) + 1 == self.fail_at:
            raise DaemonError("no space left")
        self.created.append(dict(opts))
        iid = str(max([int(i["id"]) for i in self.items] + [0]) + 1)
        self.items.append({"id": iid, "name": opts.get("name", "Instance " + iid), "ip": "192.168.241." + iid,
                           "state": "STOPPED", "owner_uid": str(instances.os.getuid())})
        return iid


class CommandTest(unittest.TestCase):
    def run_cli(self, d, *argv):
        o = cli.parser().parse_args(list(argv))
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(instances, "daemon", return_value=d), \
                mock.patch.object(instances.desktop, "write_launcher") as launcher, \
                mock.patch.object(instances, "stop_session"), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                o.fn(o)
                code = 0
            except SystemExit as e:
                code = e.code
        return code, out.getvalue(), err.getvalue(), launcher

    def test_one_is_made_as_before(self):
        d = FakeDaemon()
        code, out, err, launcher = self.run_cli(d, "create", "--name", "Farm")
        self.assertEqual((code, d.created), (0, [{"name": "Farm"}]))
        self.assertEqual(out, "Created instance #1 “Farm” (IP 192.168.241.1).\nStart it with: palemu start 1\n")
        launcher.assert_called_once_with("1", "Farm")

    def test_count_makes_that_many_numbered(self):
        d = FakeDaemon([{"id": "1", "name": "Farm 1", "ip": "x", "state": "STOPPED"}])
        code, out, err, launcher = self.run_cli(d, "create", "--name", "Farm", "--count", "3", "--memory", "2G")
        self.assertEqual(code, 0)
        self.assertEqual([c["name"] for c in d.created], ["Farm 2", "Farm 3", "Farm 4"])
        self.assertTrue(all(c["memory"] == "2G" for c in d.created))
        self.assertIn("2 of 3...", out)
        self.assertEqual(out.count("Created instance #"), 3)
        self.assertEqual(launcher.call_count, 3)

    def test_without_a_name_each_is_named_after_its_number(self):
        d = FakeDaemon()
        self.run_cli(d, "create", "--count", "2")
        self.assertEqual(d.created, [{}, {}])
        self.assertEqual([i["name"] for i in d.items], ["Instance 1", "Instance 2"])

    def test_a_failure_ends_it_and_says_what_was_made(self):
        d = FakeDaemon(fail_at=3)
        code, out, err, launcher = self.run_cli(d, "create", "--name", "Farm", "--count", "4")
        self.assertEqual((code, len(d.created)), (1, 2))
        self.assertIn("Made 2 of 4 before that: #1, #2", err)
        self.assertIn("error: no space left", err)

    def test_clones_stop_the_source_once_and_copy_it_each_time(self):
        d = FakeDaemon([{"id": "1", "name": "Main", "ip": "x", "state": "STOPPED"}])
        code, out, err, launcher = self.run_cli(d, "clone", "1", "--name", "Alt", "--count", "2")
        self.assertEqual(code, 0)
        self.assertEqual([(c["clone_from"], c["reset_ids"], c["name"]) for c in d.created],
                         [("1", "true", "Alt 1"), ("1", "true", "Alt 2")])
        self.assertEqual(out.count("Cloning #1"), 1)
        self.assertIn("palemu gsf-id ID", out)

    def test_every_setting_option_reaches_the_daemon(self):
        """add_settings names each option after its setting, which is how settings_from_args finds it."""
        d = FakeDaemon()
        self.run_cli(d, "create", "--name", "Farm", "--android", catalog.DEFAULT, "--width", "720",
                     "--height", "1280", "--dpi", "320", "--cpus", "2", "--cpuset", "0-1", "--memory", "2G",
                     "--device", "pixel", "--zoom", "auto", "--close-action", "freeze", "--idle-action", "none",
                     "--shared-folder", "off", "--prop", "ro.x=1")
        self.assertEqual(d.created, [{
            "name": "Farm", "android": catalog.DEFAULT, "width": "720", "height": "1280", "dpi": "320",
            "cpus": "2", "cpuset": "0-1", "memory": "2G", "device_model": "pixel", "zoom": "auto",
            "close_action": "freeze", "idle_action": "none", "shared_folder": "off", "prop:ro.x": "1"}])

    def test_bad_counts_are_refused_before_anything_is_made(self):
        for argv, said in ((("create", "--count", "0"), "1 or more"),
                           (("create", "--count", "65"), "room for 64 more"),
                           (("create", "--count", "2", "--name", "x" * 63), "1-64")):
            with self.subTest(argv=argv):
                d = FakeDaemon()
                with mock.patch.object(instances.os, "getuid", return_value=1000):
                    code, out, err, launcher = self.run_cli(d, *argv)
                self.assertEqual((code, d.created), (1, []))
                self.assertIn(said, err)


class FakeBackend:
    def __init__(self, fail_at=None):
        self.calls, self.fail_at = [], fail_at

    def call(self, method, values, ok=None, fail=None, **kw):
        self.calls.append((method, dict(values)))
        if self.fail_at == len(self.calls):
            fail("no space left")
        else:
            ok(str(len(self.calls) + 1))


@unittest.skipIf(actions is None, "needs GTK 4 and libadwaita")
class AppTest(unittest.TestCase):
    def window(self, fail_at=None):
        w = mock.Mock(spec=["toast", "refresh", "backend", "instances"])
        w.backend, w.instances = FakeBackend(fail_at), [{"id": "1", "name": "Farm 1"}]
        for name in ("_create", "_create_each", "_clone"):
            setattr(w, name, getattr(actions.ActionsMixin, name).__get__(w))
        return w

    def toasts(self, w):
        return [c.args[0] for c in w.toast.call_args_list]

    def test_the_count_never_reaches_the_daemon_and_names_are_numbered(self):
        w = self.window()
        with mock.patch.object(actions.desktop, "write_launcher") as launcher:
            w._create({"name": "Farm", "android": "13", dialogs.COUNT: "3"})
        self.assertEqual([v for m, v in w.backend.calls],
                         [{"name": n, "android": "13"} for n in ("Farm 2", "Farm 3", "Farm 4")])
        self.assertEqual(launcher.call_count, 3)
        self.assertIn("2 of 3", self.toasts(w)[1])
        self.assertEqual(self.toasts(w)[-1], "Created 3 devices")

    def test_one_says_what_it_always_did(self):
        w = self.window()
        with mock.patch.object(actions.desktop, "write_launcher"):
            w._create({"name": "Solo", dialogs.COUNT: "1"})
        self.assertEqual(w.backend.calls, [("Create", {"name": "Solo"})])
        self.assertEqual(self.toasts(w)[-1], "Created #2 “Solo”")

    def test_a_failure_says_how_many_were_made(self):
        w = self.window(fail_at=2)
        with mock.patch.object(actions.desktop, "write_launcher"):
            w._create({"name": "Farm", dialogs.COUNT: "3"})
        self.assertEqual(len(w.backend.calls), 2)
        self.assertEqual(self.toasts(w)[-1], "no space left (1 of 3 made)")

    def test_clones_are_counted_too(self):
        w = self.window()
        with mock.patch.object(actions.desktop, "write_launcher"):
            w._clone({"id": "1", "name": "Farm 1", "state": "STOPPED"},
                     {"clone_from": "1", "reset_ids": "true", "name": "Alt", dialogs.COUNT: "2"})
        self.assertEqual([v["name"] for m, v in w.backend.calls], ["Alt 1", "Alt 2"])
        self.assertTrue(self.toasts(w)[-1].startswith("Cloned into 2 devices"))


@unittest.skipUnless(DISPLAY, "needs GTK 4, libadwaita and a display")
class DialogTest(unittest.TestCase):
    def test_both_dialogs_ask_how_many(self):
        d = dialogs.InstanceDialog("create", lambda *a: None)
        self.assertEqual(d.values()[dialogs.COUNT], "1")
        d.count_row.set_value(4)
        self.assertEqual(d.values()[dialogs.COUNT], "4")
        got = []
        c = dialogs.CloneDialog({"id": "1", "name": "Main", "state": "STOPPED"}, lambda s, v: got.append(v))
        c.count_row.set_value(3)
        with mock.patch.object(c, "close"):
            c._on_submit()
        self.assertEqual((got[0][dialogs.COUNT], got[0]["clone_from"]), ("3", "1"))
        edit = dialogs.InstanceDialog("edit", lambda *a: None, info={
            "id": "3", "name": "T", "android": "13", "width": "720", "height": "1280", "dpi": "320", "state": "STOPPED"})
        self.assertNotIn(dialogs.COUNT, edit.values())

    def test_a_new_device_starts_as_a_portrait_phone(self):
        v = dialogs.InstanceDialog("create", lambda *a: None).values()
        self.assertEqual((v["width"], v["height"], v["dpi"], v["device_model"]), ("720", "1600", "320", "pixel_7"))
        # a device made earlier without a size shows the one it has
        old = dialogs.InstanceDialog("edit", lambda *a: None, info={"id": "3", "name": "T", "android": "13",
                                                                   "state": "STOPPED"})
        self.assertEqual(old._kind(), "tablet")
        self.assertEqual(old.dev_keys[old.device_row.get_selected()], "waydroid")


if __name__ == "__main__":
    unittest.main()
