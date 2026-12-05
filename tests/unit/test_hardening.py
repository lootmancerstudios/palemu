"""Guards between Android (untrusted), the instance owner and root on the host."""
import os
import tempfile
import threading
import types
import unittest
from unittest import mock

from palemu.daemon import util
from palemu.schema import ADMIN_SETTINGS, validate_prop, validate_setting
from palemu.session import desktop, services

from palemu.daemon import main

from .test_daemon import manager, now


class AdminSettingsTest(unittest.TestCase):
    def test_only_root_turns_them_on(self):
        for key in ADMIN_SETTINGS:
            with self.assertRaises(ValueError):
                validate_setting(key, "true", trusted=False)
            self.assertEqual(validate_setting(key, "on", trusted=True), "true")

    def test_anyone_turns_them_off(self):
        for key in ADMIN_SETTINGS:
            self.assertEqual(validate_setting(key, "false", trusted=False), "false")

    def test_other_settings_are_untouched(self):
        self.assertEqual(validate_setting("zoom", "80", trusted=False), "80")


class SetConfigAdminTest(unittest.TestCase):
    def setUp(self):
        self.m = manager()
        self.m.load = mock.Mock(return_value=types.SimpleNamespace(id="1", owner_uid=1000))
        self.m.caller = mock.Mock(return_value=1000)
        self.m.check_android = mock.Mock()
        self.cur = mock.Mock(cfg={"properties": {}})
        for p in (mock.patch.object(main.Instance, "load", return_value=self.cur),
                  mock.patch.object(main.rootfs, "android_of", return_value="13"),
                  mock.patch.object(main.GLib, "idle_add", side_effect=now)):
            p.start()
            self.addCleanup(p.stop)

    def test_owner_cannot_enable_root(self):
        done = threading.Event()
        err = mock.Mock(side_effect=lambda e: done.set())
        self.cur.set.side_effect = lambda k, v, trusted=True: validate_setting(k, v, trusted)
        self.m.SetConfig("1", {"root": "true"}, ":1.2", mock.Mock(), err)
        self.assertTrue(done.wait(5))
        self.assertIn("only be turned on by root", str(err.call_args[0][0]))
        self.cur.save.assert_not_called()


class ProtectedPropsTest(unittest.TestCase):
    def test_case_does_not_bypass(self):
        for k in ("RO.DEBUGGABLE", "Ro.Secure", "SERVICE.ADB.ROOT"):
            with self.assertRaises(ValueError):
                validate_prop(k, "1")


class BeneathTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        self.addCleanup(self.d.cleanup)
        self.root = os.path.join(self.d.name, "rootfs")
        self.outside = os.path.join(self.d.name, "host-etc")
        os.makedirs(self.root)
        os.makedirs(self.outside)

    def test_makes_missing_directories(self):
        self.assertEqual(util.beneath(self.root, "vendor/lib64/egl"), os.path.join(self.root, "vendor/lib64/egl"))
        self.assertTrue(os.path.isdir(os.path.join(self.root, "vendor/lib64/egl")))

    def test_refuses_a_planted_symlink(self):
        os.symlink(self.outside, os.path.join(self.root, "vendor"))
        for rel in ("vendor", "vendor/lib/egl", "/vendor/lib64/egl"):
            with self.assertRaises(PermissionError):
                util.beneath(self.root, rel)
        self.assertEqual(os.listdir(self.outside), [])      # nothing made through the link

    def test_file_target(self):
        os.makedirs(os.path.join(self.root, "vendor"))
        path = util.beneath(self.root, "vendor/waydroid.prop", create_dir=False)
        self.assertEqual(path, os.path.join(self.root, "vendor/waydroid.prop"))
        self.assertFalse(os.path.exists(path))              # not made: bind_file creates it
        os.symlink(os.path.join(self.outside, "shadow"), path)
        with self.assertRaises(PermissionError):
            util.beneath(self.root, "vendor/waydroid.prop", create_dir=False)


class DesktopEntryTest(unittest.TestCase):
    LAUNCHER = ["android.intent.category.LAUNCHER"]

    def test_package_names(self):
        for ok in ("com.example.app", "org.a_b.C9"):
            self.assertTrue(desktop.valid_package(ok))
        for bad in ("x\nExec=sh -c id", "../../evil.app", "com.example/../x", "a", "com.ex ample",
                    "com.ex%ample", "", None, "1com.example"):
            self.assertFalse(desktop.valid_package(bad))

    def test_injected_package_gets_no_entry(self):
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(desktop.paths, "user_applications_dir", return_value=d):
            app = {"packageName": "x.y\nExec=sh -c 'touch /tmp/pwned'", "name": "Evil",
                   "categories": self.LAUNCHER}
            desktop.write_app_entry("1", "One", app, d)
            self.assertEqual([f for f in os.listdir(d) if f.endswith(".desktop")], [])

    def test_name_cannot_add_keys(self):
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(desktop.paths, "user_applications_dir", return_value=d):
            app = {"packageName": "org.example", "name": "Ex\nExec=evil\r\x1b", "categories": self.LAUNCHER}
            desktop.write_app_entry("1", "One\nX", app, d)
            with open(os.path.join(d, "palemu.1.org.example.desktop")) as f:
                lines = f.read().splitlines()
            self.assertEqual(sum(1 for line in lines if line.startswith("Exec=")), 1)
            self.assertFalse(any("\x1b" in line for line in lines))


class ClipboardTest(unittest.TestCase):
    def service(self, mode, focused):
        handlers = {}
        iface = types.SimpleNamespace(SERVICE_NAME="clipboard", INTERFACE="i",
                                      TRANSACTION_sendClipboardData=1, TRANSACTION_getClipboardData=2)
        tools = types.SimpleNamespace(interfaces=types.SimpleNamespace(IClipboard=iface))
        with mock.patch.object(services.stock, "tools", return_value=tools), \
                mock.patch.object(services.shutil, "which", return_value="/usr/bin/x"), \
                mock.patch.object(services, "BinderService",
                                  side_effect=lambda sm, n, i, h: handlers.setdefault("h", h)):
            svc = services.clipboard_service(None, mode=mode, focused=lambda: focused)
        return svc and handlers["h"]

    def read(self, handler):
        reply = mock.Mock()
        ran = types.SimpleNamespace(returncode=0, stdout=b"hunter2")
        with mock.patch.object(services.subprocess, "run", return_value=ran) as run:
            handler(2, None, reply)
        return reply.append_string16.call_args[0][0], run.called

    def test_focus_mode_hides_the_clipboard_in_the_background(self):
        self.assertEqual(self.read(self.service("focus", False)), ("", False))

    def test_focus_mode_shares_while_focused(self):
        self.assertEqual(self.read(self.service("focus", True)), ("hunter2", True))

    def test_always(self):
        self.assertEqual(self.read(self.service("always", False))[0], "hunter2")

    def test_off(self):
        self.assertIsNone(self.service("off", True))


class PropValueTest(unittest.TestCase):
    def test_line_breaks_cannot_smuggle_a_prop(self):
        for sep in ("\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029", "\t", "\x00"):
            with self.assertRaises(ValueError, msg=repr(sep)):
                validate_prop("persist.foo", "x" + sep + "ro.debuggable=1")

    def test_length_cap(self):
        with self.assertRaises(ValueError):
            validate_prop("persist.foo", "x" * 513)
        self.assertEqual(validate_prop("ro.build.fingerprint", "google/panther/panther:13/TQ3A.230901.001/"
                                       "10750268:user/release-keys"),
                         "google/panther/panther:13/TQ3A.230901.001/10750268:user/release-keys")


class CpuBoundsTest(unittest.TestCase):
    def test_cpuset_is_bounded(self):
        self.assertEqual(validate_setting("cpuset", "0-3,8"), "0-3,8")
        for bad in ("0-50000000", "4096", "5-2"):
            with self.assertRaises(ValueError):
                validate_setting("cpuset", bad)

    def test_cpus_must_be_finite(self):
        for bad in ("nan", "inf", "-inf"):
            with self.assertRaises(ValueError):
                validate_setting("cpus", bad)


class BeneathDotsTest(unittest.TestCase):
    def test_refuses_dot_components(self):
        with tempfile.TemporaryDirectory() as d:
            for rel in ("..", "vendor/../../etc", "./vendor"):
                with self.assertRaises(PermissionError):
                    util.beneath(d, rel)


class AdminResaveTest(SetConfigAdminTest):
    """The settings dialog sends root and system_writable back as they are."""

    def save(self, current, values):
        state = dict(current)
        self.cur.get.side_effect = lambda k: state.get(k, "false")
        self.cur.getbool.side_effect = lambda k: state.get(k) == "true"

        def set_(k, v, trusted=True):
            state[k] = validate_setting(k, v, trusted)
        self.cur.set.side_effect = set_
        self.cur.cfg = {"properties": {}, "instance": {}}
        done = threading.Event()
        reply = mock.Mock(side_effect=lambda: done.set())
        err = mock.Mock(side_effect=lambda e: done.set())
        self.m.SetConfig("1", values, ":1.2", reply, err)
        self.assertTrue(done.wait(5))
        return state, err

    def test_owner_may_send_back_what_root_turned_on(self):
        state, err = self.save({"root": "true"}, {"root": "true", "zoom": "90"})
        err.assert_not_called()
        self.assertEqual(state["zoom"], "90")

    def test_turning_system_writable_off_drops_its_changes(self):
        _state, err = self.save({"system_writable": "true"}, {"system_writable": "false"})
        err.assert_not_called()
        self.assertEqual(self.cur.cfg["instance"].get("wipe_overlay_rw"), "true")


class FocusTrackingTest(unittest.TestCase):
    def setUp(self):
        from palemu.session.proxy import common, session
        self.session = session
        common.FOCUSED.clear()
        self.addCleanup(common.FOCUSED.clear)
        self.events = []

    def conn(self):
        s = self.session.Session.__new__(self.session.Session)
        s.emit = self.events.append
        return s

    def test_closing_a_focused_connection_drops_focus(self):
        a, b = self.conn(), self.conn()
        a._focus(True)
        b._focus(True)
        a._focus(False)
        self.assertEqual(self.events, ["focus 1"])          # b still has it
        b._focus(False)                                     # what close() does
        self.assertEqual(self.events, ["focus 1", "focus 0"])


class CloneOrderTest(unittest.TestCase):
    def clone(self, src_settings, uid=1000):
        m = manager()
        m.check_android = mock.Mock()
        m.set_transient = mock.Mock()
        m.refresh_hosts = mock.Mock()
        order = []
        src = mock.Mock(cfg={"instance": dict(src_settings), "properties": {}})
        src.get.return_value = "13"
        new = mock.Mock(cfg={"instance": {}, "properties": {}}, data_dir="/x/2/data", dir="/x/2")
        patches = [
            mock.patch.object(main.Instance, "load", return_value=src),
            mock.patch.object(main.Instance, "new", return_value=new),
            mock.patch.object(main.images, "latest", return_value="1-1"),
            mock.patch.object(main.os, "listdir", return_value=["1"]),
            mock.patch.object(main.os.path, "exists", return_value=False),
            mock.patch.object(main.os.path, "isdir", return_value=False),
            mock.patch.object(main.os, "chown"),
            mock.patch.object(main.rootfs, "give_data"),
            mock.patch.object(main.rootfs, "ensure_dirs", side_effect=lambda i, **kw: order.append("dirs")),
            mock.patch.object(main.rootfs, "guard_data", side_effect=lambda i: order.append("guard")),
            mock.patch.object(main.storage, "copy_data", side_effect=lambda a, b: order.append("copy " + b)),
            mock.patch.object(main.storage, "reset_ids_offline"),
            mock.patch.object(main.GLib, "idle_add"),
        ]
        for pt in patches:
            pt.start()
            self.addCleanup(pt.stop)
        m._create_from(uid, {}, "1", "/x/1/data", True)
        return order, new.cfg["instance"]

    def test_data_is_guarded_before_anything_is_copied(self):
        order, _ = self.clone({})
        self.assertEqual(order[:2], ["dirs", "guard"])
        self.assertIn("copy /x/2/data", order)

    def test_owner_clone_drops_admin_settings_and_system_changes(self):
        order, settings = self.clone({"root": "true", "system_writable": "true"})
        self.assertEqual((settings["root"], settings["system_writable"]), ("false", "false"))
        self.assertNotIn("copy /x/2/overlay_rw", order)

    def test_plain_clone_keeps_system_changes(self):
        order, _ = self.clone({})
        self.assertIn("copy /x/2/overlay_rw", order)


class PrivateStageTest(unittest.TestCase):
    """A running device's Wayland and sound sockets are bound under the staging dir: no other
    account may reach them."""

    def test_the_staging_dir_and_its_parent_are_root_s_alone(self):
        from palemu.daemon import container
        with tempfile.TemporaryDirectory() as d:
            parent = os.path.join(d, "instances")
            os.makedirs(parent, mode=0o755)
            os.chmod(parent, 0o755)
            stage = os.path.join(parent, "3")
            with mock.patch.object(container.os, "chown") as chown:
                container.private_stage(stage)
            for p in (parent, stage):
                self.assertEqual(os.stat(p).st_mode & 0o777, 0o700)
                chown.assert_any_call(p, 0, 0, follow_symlinks=False)


class RootfsPropTest(unittest.TestCase):
    """build.prop in a device's root is Android's to change (system_writable): never a link out,
    a FIFO to hang on, or a file of any size."""

    def test_only_a_regular_file_beneath_the_root(self):
        from palemu.daemon import rootfs
        with tempfile.TemporaryDirectory() as d:
            inst = types.SimpleNamespace(rootfs=os.path.join(d, "root"))
            os.makedirs(os.path.join(inst.rootfs, "system"))
            prop = os.path.join(inst.rootfs, "system", "build.prop")
            with open(prop, "w") as f:
                f.write("# build\nro.build.version.sdk=33\n")
            self.assertEqual(rootfs.rootfs_prop(inst, "system/build.prop", "ro.build.version.sdk"), "33")
            outside = os.path.join(d, "host.prop")
            with open(outside, "w") as f:
                f.write("ro.build.version.sdk=99\n")
            os.unlink(prop)
            os.symlink(outside, prop)
            self.assertEqual(rootfs.rootfs_prop(inst, "system/build.prop", "ro.build.version.sdk"), "")
            os.unlink(prop)
            os.mkfifo(prop)
            self.assertEqual(rootfs.rootfs_prop(inst, "system/build.prop", "ro.build.version.sdk"), "")


class CopyIntoGuardTest(unittest.TestCase):
    """A guarded data dir is a directory bound onto itself: os.path.ismount() can't see that."""

    def test_copies_into_a_guarded_dir_without_replacing_it(self):
        from palemu.daemon import storage
        with tempfile.TemporaryDirectory() as d:
            dst = os.path.join(d, "data")
            os.makedirs(dst)
            with mock.patch.object(storage, "is_mount", return_value=True), \
                    mock.patch.object(storage, "copy_tree") as copy, \
                    mock.patch.object(storage.shutil, "rmtree") as rmtree:
                storage.copy_data("/src", dst)
            rmtree.assert_not_called()
            copy.assert_called_once_with("/src", dst)

    def test_refuses_a_guarded_dir_that_is_not_empty(self):
        from palemu.daemon import storage
        with tempfile.TemporaryDirectory() as d:
            open(os.path.join(d, "left"), "w").close()
            with mock.patch.object(storage, "is_mount", return_value=True):
                with self.assertRaises(RuntimeError):
                    storage.copy_data("/src", d)


class DeviceNodeTest(unittest.TestCase):
    def test_risky_nodes_dropped_and_debugfs_narrowed(self):
        from palemu.daemon import hostdev
        nodes = ["lxc.mount.entry = /dev/video0 dev/video0 none bind,create=file,optional 0 0",
                 "lxc.mount.entry = /dev/fb0 dev/fb0 none bind,create=file,optional 0 0",
                 "lxc.mount.entry = /dev/uhid dev/uhid none bind,create=file,optional 0 0",
                 "lxc.mount.entry = /sys/kernel/debug sys/kernel/debug none rbind,create=dir,optional 0 0",
                 "lxc.mount.entry = /dev/null dev/null none bind,create=file,optional 0 0"]
        out = hostdev.harden_nodes(nodes)
        text = "\n".join(out)
        for gone in ("/dev/video0", "/dev/fb0", "/dev/uhid", "/sys/kernel/debug sys"):
            self.assertNotIn(gone, text)
        self.assertIn("/sys/kernel/debug/sync sys/kernel/debug/sync", text)
        self.assertIn("/dev/null dev/null", text)

    def test_device_cgroup_denies_all_but_what_is_given(self):
        from palemu.daemon import hostdev
        rules = hostdev.device_rules(["lxc.mount.entry = /dev/null dev/null none bind 0 0",
                                        "lxc.mount.entry = tmpfs dev tmpfs nosuid 0 0"])
        lines = rules.splitlines()
        self.assertEqual(lines[0], "lxc.cgroup2.devices.deny = a")
        self.assertNotIn("lxc.cgroup2.devices.allow = a", rules)
        self.assertIn("lxc.cgroup2.devices.allow = c 1:3 rwm", lines)
        self.assertFalse(any(" b 8:" in l or " c 10:223" in l or " c 10:239" in l for l in lines))  # disks, uinput, uhid

    def test_private_nodes_leave_the_hosts_alone(self):
        from palemu.daemon import hostdev
        with tempfile.TemporaryDirectory() as d:
            inst = mock.Mock(id="1", lxc_dir=d)
            fake = os.stat("/dev/null")
            with mock.patch.object(hostdev, "_char_dev", return_value=fake), \
                    mock.patch.object(hostdev.os, "mknod") as mknod, \
                    mock.patch.object(hostdev.os, "chmod") as chmod:
                out = hostdev.private_nodes(inst, ["lxc.mount.entry = /dev/dri/renderD128 dev/dri/renderD128 none bind 0 0",
                                                     "lxc.mount.entry = /dev/null dev/null none bind 0 0"])
            own = os.path.join(d, "dev", "dri_renderD128")
            self.assertEqual(out[0], "lxc.mount.entry = {} dev/dri/renderD128 none bind 0 0".format(own))
            self.assertEqual(out[1], "lxc.mount.entry = /dev/null dev/null none bind 0 0")
            mknod.assert_called_once()
            self.assertEqual([c.args[0] for c in chmod.call_args_list], [own])   # never the host's node


class ReexecTest(unittest.TestCase):
    def test_root_only_paths(self):
        from palemu.cli import inside
        with tempfile.TemporaryDirectory() as d:
            self.assertFalse(inside.root_only(d))          # the user's own directory
        self.assertTrue(inside.root_only("/usr"))


class WallpaperTest(unittest.TestCase):
    def test_only_images_are_kept(self):
        from palemu.daemon import wallpaper
        with tempfile.TemporaryDirectory() as d:
            inst = mock.Mock(dir=d)

            def fd_of(data):
                f = tempfile.TemporaryFile()
                f.write(data)
                f.seek(0)
                self.addCleanup(f.close)
                return f.fileno()
            wallpaper.set_wallpaper(inst, fd_of(b"\xff\xd8\xff\xe0jpeg"))
            path = wallpaper.wallpaper_path(inst)
            self.assertEqual(oct(os.stat(path).st_mode & 0o777), "0o644")
            with self.assertRaises(ValueError):
                wallpaper.set_wallpaper(inst, fd_of(b"root:x:0:0:root:/root:/bin/bash\n"))   # not an image
            self.assertTrue(os.path.exists(path))           # the old one stays
            wallpaper.set_wallpaper(inst, None)
            self.assertFalse(os.path.exists(path))


class CloneSignOutTest(unittest.TestCase):
    def test_reset_removes_the_account_databases(self):
        from palemu.daemon import storage
        with tempfile.TemporaryDirectory() as d:
            made = []
            for rel in ("system_ce/0/accounts_ce.db", "system_ce/0/accounts_ce.db-journal",
                        "system_de/0/accounts_de.db", "system/users/0/settings_ssaid.xml",
                        "system_ce/0/other.db"):
                p = os.path.join(d, rel)
                os.makedirs(os.path.dirname(p), exist_ok=True)
                open(p, "w").close()
                made.append(p)
            storage.reset_ids_offline(d)
            self.assertEqual([os.path.exists(p) for p in made], [False, False, False, False, True])

    def test_a_failed_clear_leaves_the_reset_pending(self):
        from palemu.daemon import storage
        res = {"list": mock.Mock(stdout="package:com.google.android.gms\n"),
               "clear": mock.Mock(stdout="Error: busy", stderr="")}
        with mock.patch.object(storage, "attach",
                               side_effect=lambda iid, cmd, check=True: res["list"] if "list" in cmd
                               else res["clear"] if "clear" in cmd else mock.Mock(stdout="")):
            with self.assertRaises(RuntimeError):
                storage.reset_ids_online("2")


class NotificationTest(unittest.TestCase):
    """Android's notifications are an app's words: shown as text, with a picture the server can
    read, and not so many that they flood the desktop."""

    def notifications(self):
        from palemu.session import services
        n = services.Notifications.__new__(services.Notifications)
        n.inst_id, n.inst_name, n.I = "2", "Farm", types.SimpleNamespace(ID_NONE=0)
        n.recent = __import__("collections").deque()
        n.proxy = mock.Mock()
        n.proxy.Notify.return_value = 7
        return services, n

    def post(self, n, replaces=0, body="hi", image=None):
        return n._notify(replaces, "Game", "com.game", "Title", body, [], image, "", False, -1, False, False, 1)

    def test_text_and_pictures(self):
        services, n = self.notifications()
        self.post(n, body='<a href="https://x">claim</a> & win')
        self.assertEqual(n.proxy.Notify.call_args.args[4], '&lt;a href="https://x"&gt;claim&lt;/a&gt; &amp; win')
        self.post(n, image=(2, 2, 8, True, b"\0" * 16))
        self.assertIn("image-data", n.proxy.Notify.call_args.args[6])
        self.post(n, image=(4096, 4096, 16, True, b"\0" * 16))            # sizes the data doesn't have
        self.assertNotIn("image-data", n.proxy.Notify.call_args.args[6])

    def test_a_flood_is_held_back_but_updates_go_on(self):
        services, n = self.notifications()
        shown = [self.post(n) for _ in range(services.NEW_NOTIFICATIONS_MAX + 5)]
        self.assertEqual(shown.count(0), 5)
        self.assertEqual(self.post(n, replaces=7), 7)                    # a progress bar moving
        n.recent.clear()                                                 # a minute later
        self.assertEqual(self.post(n), 7)


if __name__ == "__main__":
    unittest.main()
