# SPDX-License-Identifier: GPL-3.0-or-later
"""The dialogs that change a device: they stay until what was filled in is taken, send only what was
changed, and turn on what only root may through the password prompt; and the list behind them."""
import gc
import unittest
import weakref
from unittest import mock

try:
    from palemu.gui import dialogs              # first: it says which GTK and libadwaita
    from palemu.gui import about, actions, listrows, rootcmd, rows, settings, widgets, window
    from gi.repository import Adw, Gdk, GLib, Gtk
    # GTK 4.20 and newer start without a screen too: a widget made then crashes
    DISPLAY = Gtk.init_check() and Gdk.Display.get_default() is not None
except (ImportError, ValueError):     # no GTK 4 / libadwaita typelibs (CI)
    dialogs = None
    DISPLAY = False

INFO = {"id": "3", "index": "3", "name": "T", "android": "13", "width": "720", "height": "1280", "dpi": "320",
        "state": "STOPPED", "cpus": "2", "memory": "4G", "performance": "custom", "volume": "50"}


class Backend:
    """SetConfig and Create, answered at once; error: what they are refused with."""

    def __init__(self, error=""):
        self.calls, self.error = [], error

    def call(self, method, *args, ok=None, fail=None, **kw):
        self.calls.append((method, args, kw))
        fail(self.error) if self.error else ok("7")


def edit(submit=lambda *_a: None, **info):
    return dialogs.InstanceDialog("edit", submit, info=dict(INFO, **info))


@unittest.skipUnless(DISPLAY, "needs GTK 4, libadwaita and a display")
class AnswerTest(unittest.TestCase):
    def test_it_stays_until_the_answer_and_shows_an_error(self):
        dlg = edit()
        dlg.name_row.set_text("My name")
        with mock.patch.object(dlg, "close") as close:
            dlg._on_submit()
            self.assertFalse(dlg.form.get_sensitive() or dlg.submit.get_sensitive())
            self.assertTrue(dlg.answer("no <such> & such"))
            self.assertTrue(dlg.message.get_revealed() and dlg.form.get_sensitive() and dlg.submit.get_sensitive())
            self.assertEqual((dlg.message.get_title(), dlg.message.get_use_markup()), ("no <such> & such", False))
            self.assertEqual(dlg.name_row.get_text(), "My name")
            close.assert_not_called()
            dlg._on_submit()
            self.assertFalse(dlg.message.get_revealed())
            self.assertTrue(dlg.answer())
            close.assert_called_once_with()
            self.assertFalse(dlg.answer("too late"))

    def test_closed_while_waiting_the_error_is_told_elsewhere(self):
        for window_answer in (True, False):
            with self.subTest(window_answer=window_answer):
                win = mock.Mock(backend=Backend("no space left"), instances=[INFO])
                dlg = edit()
                dlg.gone = not window_answer
                actions.ActionsMixin._save(win, "3", {"name": "N"}, INFO, dlg.answer)
                self.assertEqual(win.toast.called, not window_answer)

    def test_a_closed_dialog_is_freed(self):
        holder = []
        holder.append(dialogs.InstanceDialog("edit", lambda *_a: holder and None, info=dict(INFO)))
        ref = weakref.ref(holder[0])
        holder[0].emit("closed")
        holder.clear()
        while GLib.MainContext.default().iteration(False):
            pass
        gc.collect()
        self.assertIsNone(ref())


@unittest.skipUnless(DISPLAY, "needs GTK 4, libadwaita and a display")
class ChangesTest(unittest.TestCase):
    def test_only_what_was_changed_is_sent(self):
        got = []
        dlg = edit(lambda iid, values: got.append((iid, values)))
        self.assertEqual(dlg.changes(), {})
        dlg.name_row.set_text("Other")
        dlg._on_submit()
        self.assertEqual(got, [("3", {"name": "Other"})])

    def test_settings_that_belong_together_go_together(self):
        dlg = edit()
        values = dlg.values()
        with mock.patch.object(dlg, "values", return_value=dict(values, height="1600")):
            self.assertEqual(dlg.changes(), {"width": "720", "height": "1600", "dpi": "320"})

    def test_names_and_paths_with_markup_characters_show_as_written(self):
        dlg = dialogs.CloneDialog({"id": "1", "name": "A & <B>", "state": "RUNNING"}, lambda *_a: None)
        found = []

        def look(w):
            while w:
                if isinstance(w, Adw.PreferencesGroup):
                    found.append(w.get_description() or "")
                if isinstance(w, Adw.ActionRow):
                    found.append(w.get_title())
                look(w.get_first_child())
                w = w.get_next_sibling()
        look(dlg.get_child())
        self.assertEqual(sum("A &amp; &lt;B&gt;" in t for t in found), 2, found)
        dlg = edit(shared_folder="/mnt/A & B", shared_status="no <such> folder")
        self.assertEqual(dlg.shared_row.get_subtitle(), "no &lt;such&gt; folder")
        self.assertIn("A &amp; B", dlg.shared_dir_row.get_subtitle())


@unittest.skipIf(dialogs is None, "needs GTK 4 and libadwaita")
class SaveTest(unittest.TestCase):
    def save(self, values, before=INFO, refused="", error=""):
        backend, ok, fail = Backend(error), mock.Mock(), mock.Mock()
        with mock.patch.object(dialogs, "turn_on", side_effect=lambda ids, what, done: done(refused)) as turn_on:
            dialogs.save_settings(backend, before, values, ok, fail)
        return backend.calls, turn_on.call_args and turn_on.call_args.args[:2], ok, fail

    def test_what_only_root_may_turn_on_goes_through_the_password_prompt(self):
        calls, asked, ok, _ = self.save({"name": "N", "root": "true", "system_writable": "false"})
        self.assertEqual([c[:2] for c in calls], [("SetConfig", ("3", {"name": "N", "system_writable": "false"}))])
        self.assertEqual(asked, (["3"], ["root"]))
        ok.assert_called_once_with(True, "")

    def test_a_refusal_loses_only_that(self):
        calls, _, ok, fail = self.save({"name": "N", "root": "true"}, refused="Root was not turned on")
        self.assertEqual(calls[0][1], ("3", {"name": "N"}))
        ok.assert_called_once_with(False, "Root was not turned on")
        fail.assert_not_called()

    def test_off_or_on_already_asks_nothing(self):
        for value, was in (("false", "true"), ("true", "true")):
            with self.subTest(value=value):
                _, asked, _, _ = self.save({"root": value}, before=dict(INFO, root=was))
                self.assertIsNone(asked)

    def test_a_refused_save_doesnt_ask_for_the_password(self):
        _, asked, ok, fail = self.save({"name": "", "root": "true"}, error="bad name")
        self.assertIsNone(asked)
        ok.assert_not_called()
        fail.assert_called_once_with("bad name")

    def test_a_save_waits_as_long_as_the_device_is_busy(self):
        calls, *_ = self.save({"name": "N"})
        self.assertNotIn("timeout", calls[0][2])

    def test_new_devices_are_turned_on_with_one_prompt(self):
        w = mock.Mock(spec=["toast", "refresh", "backend", "instances"])
        w.backend, w.instances = mock.Mock(), []
        ids = iter("789")
        w.backend.call.side_effect = lambda _m, _v, ok, fail: ok(next(ids))
        w._create_each = actions.ActionsMixin._create_each.__get__(w)
        with mock.patch.object(actions, "turn_on", side_effect=lambda _i, _w, done: done("")) as turn_on, \
                mock.patch.object(actions.desktop, "write_launcher"), mock.patch.object(actions.GLib, "timeout_add"):
            actions.ActionsMixin._create(w, {"name": "F", "root": "true", dialogs.COUNT: "3"})
        self.assertEqual([c.args[1] for c in w.backend.call.call_args_list], [{"name": "F " + n} for n in "123"])
        self.assertEqual(turn_on.call_args.args[:2], (["7", "8", "9"], ["root"]))
        self.assertEqual(turn_on.call_count, 1)

    def test_a_refused_new_device_is_told_in_the_dialog(self):
        w = mock.Mock(spec=["toast", "refresh", "backend", "instances"])
        w.backend, w.instances, answer = Backend("no space left"), [], mock.Mock(return_value=True)
        w._create_each = actions.ActionsMixin._create_each.__get__(w)
        later = []
        with mock.patch.object(actions.GLib, "timeout_add", lambda _ms, f: later.append(f)):
            actions.ActionsMixin._create(w, {"name": "F", dialogs.COUNT: "1"}, answer)
        later[0]()                          # it doesn't close what shows the error
        answer.assert_called_once_with("no space left")
        self.assertNotIn("no space left", [c.args[0] for c in w.toast.call_args_list])


@unittest.skipIf(dialogs is None, "needs GTK 4 and libadwaita")
class RootCommandTest(unittest.TestCase):
    def turn_on(self, ids, status=0, out="", settings=("root",)):
        told = []
        with mock.patch.object(rootcmd.shutil, "which", return_value="/usr/bin/palemu"), \
                mock.patch.object(rootcmd, "root_only", return_value=True), \
                mock.patch.object(rootcmd, "pkexec", side_effect=lambda _argv, done: done(status, out) or "") as pkexec:
            rootcmd.turn_on(ids, list(settings), told.append)
        return pkexec.call_args.args[0], told[0]

    def test_the_command(self):
        argv, told = self.turn_on(["3"], settings=("root", "system_writable"))
        self.assertEqual((argv, told), (["/usr/bin/palemu", "config", "3", "set", "root", "true",
                                         "system_writable", "true"], ""))
        argv, _ = self.turn_on(["3", "4"])
        self.assertEqual(argv, ["sh", "-c", "/usr/bin/palemu config 3 set root true && "
                                            "/usr/bin/palemu config 4 set root true"])

    def test_what_went_wrong_is_told(self):
        for status, out, said in ((None, "", "Root was not turned on: the password prompt was closed. Everything"),
                                  (1, "x\nerror: no such instance\n", "not turned on: no such instance."),
                                  (3, "", "exit status 3")):
            with self.subTest(status=status):
                self.assertIn(said, self.turn_on(["3"], status, out)[1])

    def test_a_palemu_that_isnt_root_s_never_runs_as_root(self):
        told = []
        with mock.patch.object(rootcmd.shutil, "which", return_value="/usr/local/bin/palemu"), \
                mock.patch.object(rootcmd, "root_only", return_value=False), \
                mock.patch.object(rootcmd, "pkexec") as pkexec:
            rootcmd.turn_on(["3"], ["root"], told.append)
        pkexec.assert_not_called()
        self.assertIn("installed Palemu", told[0])

    def test_a_prompt_that_cant_be_shown_isnt_a_cancelled_one(self):
        for status, out, given in ((126, "", (None, "")), (0, "fine", (0, "fine")),
                                   (127, "Error: no authentication agent found.", (127, rootcmd.NO_PROMPT)),
                                   (127, "Error executing command as another user: Not authorized", None)):
            proc, got = mock.Mock(), []
            proc.communicate_utf8_finish.return_value = (True, out, "")
            proc.get_exit_status.return_value = status
            with self.subTest(status=status, out=out), \
                    mock.patch.object(rootcmd.Gio.Subprocess, "new", return_value=proc):
                rootcmd.pkexec(["x"], lambda *a: got.append(a))
                proc.communicate_utf8_async.call_args.args[2](proc, None)
                if given:
                    self.assertEqual(got, [given])
                else:
                    self.assertEqual(got[0][0], 127)
                    self.assertIn("weren't allowed", got[0][1])


@unittest.skipUnless(DISPLAY, "needs GTK 4, libadwaita and a display")
class SettingsAppTest(unittest.TestCase):
    def test_an_error_goes_to_the_open_dialog_else_to_an_alert(self):
        for is_open in (True, False):
            app = settings.SettingsApp()
            app.backend, app.quit = Backend("no space left"), mock.Mock()
            answer = mock.Mock(return_value=is_open)
            with self.subTest(is_open=is_open), mock.patch.object(app, "alert") as alert, \
                    mock.patch.object(app, "quit_if_idle"):
                app.save(INFO, {"name": "N"}, answer)
                answer.assert_called_once_with("no space left")
                self.assertEqual(alert.called, not is_open)
                self.assertEqual(app.busy, 0 if is_open else 1)

    def test_after_an_update_the_next_click_starts_the_new_version(self):
        app = settings.SettingsApp()
        app.backend = mock.Mock()
        with mock.patch.object(app, "quit") as quit_, \
                mock.patch.object(settings.updates, "installed", return_value="99.0"):
            app.windows["x"] = mock.Mock()
            app.quit_if_idle()
            quit_.assert_not_called()
            app.windows.clear()
            app.quit_if_idle()
            quit_.assert_called_once_with()

    def test_an_installed_update_isnt_offered_again(self):
        with mock.patch.object(dialogs.updates, "checking", return_value=False), \
                mock.patch.object(dialogs.updates, "known", return_value="99.0"), \
                mock.patch.object(dialogs.updates, "installed", return_value="99.0"):
            dlg = dialogs.InstanceDialog("edit", lambda *_a: None, info=dict(INFO), count_running=lambda then: then(0))
        self.assertIn("99.0 is installed", dlg.update_row.get_title())
        self.assertFalse(dlg.update_dot.get_visible())


@unittest.skipUnless(DISPLAY, "needs GTK 4, libadwaita and a display")
class ListTest(unittest.TestCase):
    def test_a_narrow_row_leaves_out_the_disk_use_and_the_limits(self):
        info = dict(INFO, disk_used="5000000000")
        win = mock.Mock(narrow=False, busy=set())
        win.dot.return_value = "o"
        row = listrows.InstanceRow(win, info)
        self.assertTrue(row.disk.get_visible())
        self.assertIn("2 CPU", row.get_subtitle())
        win.narrow = True
        row.update(info)
        self.assertFalse(row.disk.get_visible())
        self.assertNotIn("CPU", row.get_subtitle())
        self.assertIn("Stopped", row.get_subtitle())
        self.assertEqual(row.get_subtitle_lines(), 2)

    def test_a_new_device_takes_its_place_by_number(self):
        with mock.patch.object(window, "Backend"):
            win = window.MainWindow(None)
        self.addCleanup(win.destroy)
        for numbers in ("13", "123"):
            win.instances = [dict(INFO, id=n, index=n, name="N" + n) for n in numbers]
            win._sync_rows()
        found, i = [], 0
        while win.list.get_row_at_index(i):
            row = win.list.get_row_at_index(i)
            if isinstance(row, listrows.InstanceRow):
                found.append(row.info["id"])
            i += 1
        self.assertEqual(found, ["1", "2", "3"])

    def test_a_short_value_never_wraps_beside_a_long_subtitle(self):
        labels = {}
        for text in ("Automatic", "GPU 1: Advanced Micro Devices Radeon Pro"):
            row = rows.combo("GPU", [("x", text)], subtitle="A long line about it. " * 9)
            group = Adw.PreferencesGroup()
            group.add(row)
            win = Gtk.Window(child=group, default_width=360)
            win.present()
            self.addCleanup(win.destroy)

            def look(w):
                while w:
                    if isinstance(w, Gtk.Label) and w.get_label() == text and w.get_mapped():
                        labels[text] = w
                    look(w.get_first_child())
                    w = w.get_next_sibling()
            end = GLib.get_monotonic_time() + 3_000_000
            while text not in labels and GLib.get_monotonic_time() < end:
                GLib.MainContext.default().iteration(False)
                look(row)
        short, long = labels.values()
        self.assertEqual(short.get_layout().get_line_count(), 1)
        self.assertGreater(long.get_layout().get_line_count(), 1)
        for line in range(long.get_layout().get_line_count() - 1):      # between words only
            at = long.get_layout().get_line_readonly(line)
            self.assertEqual(long.get_label()[at.start_index + at.length - 1], " ")


@unittest.skipUnless(DISPLAY, "needs GTK 4, libadwaita and a display")
class ToastTest(unittest.TestCase):
    def test_a_long_text_wraps_and_stays_to_be_read(self):
        overlay = mock.Mock()
        text = "Android in #1 is not responding & may be booting. " * 4
        t = widgets.toast(overlay, text)
        self.assertEqual((t.get_custom_title().get_label(), t.get_custom_title().get_wrap()), (text, True))
        self.assertGreaterEqual(t.get_timeout(), 10)
        self.assertIsNone(widgets.toast(overlay, "Saved").get_custom_title())


@unittest.skipUnless(DISPLAY, "needs GTK 4, libadwaita and a display")
class AboutTest(unittest.TestCase):
    def test_the_details_come_from_a_process_of_their_own(self):
        with mock.patch.object(about, "run_cli") as run, mock.patch.object(about.report, "build") as build:
            dlg = about.about_dialog()
            build.assert_not_called()
            self.assertEqual(run.call_args.args[0], ["report", "--stdout"])
            run.call_args.args[1](True, "Palemu 1")
        self.assertEqual(dlg.get_debug_info(), "Palemu 1")


if __name__ == "__main__":
    unittest.main()
