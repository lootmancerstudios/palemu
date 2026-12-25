# SPDX-License-Identifier: GPL-3.0-or-later
"""The root daemon keeps its main loop free and its state watcher alive."""
import collections
import os
import subprocess
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

from palemu.daemon import creating, helpers, lifecycle, main, rotation, status, watcher


def manager():
    m = main.Manager.__new__(main.Manager)
    m.locks = collections.defaultdict(threading.Lock)
    m.transient, m.known, m.sessions, m.helpers, m.key_fds = {}, {}, {}, {}, {}
    m.disk, m.last_close, m.picked, m.stopping_by_us = {}, {}, set(), set()
    m.key_lock = threading.Lock()
    m.config_turn, m.broken = {}, {}
    m.sync_failed = None
    m.syncing, m.reboots = threading.Event(), {}
    m.StateChanged, m.ConfigChanged, m.InstanceFailed = mock.Mock(), mock.Mock(), mock.Mock()
    m.shares = main.sharing.Shares()
    m.net, m.cast_relay = mock.Mock(), None
    return m


def now(f, *a):
    f(*a)


class SetConfigTest(unittest.TestCase):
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

    def test_waits_for_the_lock_in_a_worker(self):
        done = threading.Event()
        reply = mock.Mock(side_effect=lambda: done.set())
        with self.m.locks["1"]:             # an APK install holding the instance
            self.m.SetConfig("1", {"zoom": "80"}, ":1.2", reply, mock.Mock())
            self.assertFalse(done.wait(0.2))
            self.m.ConfigChanged.assert_not_called()
        self.assertTrue(done.wait(5))
        self.cur.set.assert_called_once_with("zoom", "80", trusted=False)
        self.cur.save.assert_called_once()
        self.m.ConfigChanged.assert_called_once_with("1")

    def test_saves_in_the_order_they_came(self):
        class LastComesFirst:
            """An instance lock whose later waiters win it."""
            lock, n = threading.Lock(), 0

            def __enter__(self):
                self.n += 1
                time.sleep(0.1 / self.n)
                self.lock.acquire()

            def __exit__(self, *a):
                self.lock.release()
        self.m.locks["1"] = LastComesFirst()
        replies = threading.Semaphore(0)
        for z in range(8):
            self.m.SetConfig("1", {"zoom": str(z)}, ":1.2", replies.release, mock.Mock())
        for _ in range(8):
            self.assertTrue(replies.acquire(timeout=5))
        self.assertEqual([c.args[1] for c in self.cur.set.call_args_list], [str(z) for z in range(8)])

    def test_invalid_value_reaches_the_caller(self):
        failed = threading.Event()
        errors = []
        self.cur.set.side_effect = ValueError("bad zoom")
        self.m.SetConfig("1", {"zoom": "x"}, ":1.2", mock.Mock(),
                         lambda e: (errors.append(e), failed.set()))
        self.assertTrue(failed.wait(5))
        self.assertTrue(errors[0].get_dbus_name().endswith(".InvalidArgs"))
        self.cur.save.assert_not_called()
        self.m.ConfigChanged.assert_not_called()


class WatcherTest(unittest.TestCase):
    def setUp(self):
        self.m = manager()
        self.idle = mock.Mock()
        self.up = set()
        for p in (mock.patch.object(watcher, "list_ids", return_value=["1"]),
                  mock.patch.object(watcher, "active_ids", lambda: self.up),
                  mock.patch.object(main.GLib, "idle_add", self.idle)):
            p.start()
            self.addCleanup(p.stop)

    def test_survives_a_failing_lxc_info(self):
        with mock.patch.object(watcher, "lxc_state", side_effect=OSError("fork failed")), \
                mock.patch.object(watcher, "log") as log:
            self.m._watch_tick(2)
        log.exception.assert_called_once()

    def test_reboot_seen_through_stopping_still_reaches_on_observed(self):
        self.m.known["1"] = "RUNNING"
        self.m.run_async = mock.Mock()
        with mock.patch.object(watcher, "lxc_state", return_value="STOPPING"):
            self.m._watch_tick(2)
        self.idle.assert_not_called()       # on the way: nothing recorded
        with mock.patch.object(watcher, "lxc_state", return_value="STOPPED"):
            self.m._watch_tick(3)
        self.idle.assert_called_once_with(self.m._on_observed, "1", "STOPPED")
        self.m._on_observed("1", "STOPPED")
        self.m.run_async.assert_called_once()    # cleanup (no session: not a reboot)

    def test_stopped_instance_without_a_container_is_not_polled(self):
        self.m.known["1"] = "STOPPED"
        with mock.patch.object(watcher, "lxc_state") as state:
            self.m._watch_tick(2)
        state.assert_not_called()

    def test_running_instance_recorded_as_stopped_is_corrected(self):
        self.m.known["1"] = "STOPPED"           # a failed lxc-info right after its start
        self.up.add("1")
        with mock.patch.object(watcher, "lxc_state", return_value="RUNNING"):
            self.m._watch_tick(2)
        self.idle.assert_called_once_with(self.m._on_observed, "1", "RUNNING")

    def test_failed_stock_sync_is_retried_only_for_new_images(self):
        with mock.patch.object(watcher, "lxc_state", return_value="STOPPED"), mock.patch.object(watcher, "log"), \
                mock.patch.multiple(main.images, stock_image_id=mock.DEFAULT, stock_is_newer=mock.DEFAULT,
                                    stock_busy=mock.DEFAULT, ensure_synced=mock.DEFAULT) as im:
            im["stock_image_id"].return_value = "1-1"
            im["stock_is_newer"].return_value = True
            im["stock_busy"].return_value = False
            im["ensure_synced"].side_effect = RuntimeError("no space left")

            class Now:      # the sync's thread, run on the spot
                def __init__(self, target, args=(), **_):
                    self.run = lambda: target(*args)

                def start(self):
                    self.run()
            stack = mock.patch.object(watcher.threading, "Thread", Now)
            stack.start()
            self.addCleanup(stack.stop)
            self.m._watch_tick(1)
            self.m._watch_tick(11)
            self.assertEqual(im["ensure_synced"].call_count, 1)
            im["stock_image_id"].return_value = "2-2"
            im["ensure_synced"].side_effect = None
            self.m._watch_tick(21)
            self.assertEqual(im["ensure_synced"].call_count, 2)
            self.assertIsNone(self.m.sync_failed)

    def test_sync_runs_off_the_watcher_thread(self):
        started = []
        with mock.patch.object(watcher, "lxc_state", return_value="STOPPED"), mock.patch.object(watcher, "log"), \
                mock.patch.multiple(main.images, stock_image_id=mock.DEFAULT, stock_is_newer=mock.DEFAULT,
                                    stock_busy=mock.DEFAULT, ensure_synced=mock.DEFAULT) as im, \
                mock.patch.object(watcher.threading, "Thread", lambda target, args=(), **k: mock.Mock(
                    start=lambda: started.append(args))):
            im["stock_image_id"].return_value = "1-1"
            im["stock_is_newer"].return_value = True
            im["stock_busy"].return_value = False
            self.m._watch_tick(1)
            self.m._watch_tick(11)          # still syncing: no second one
        self.assertEqual(started, [("1-1",)])
        im["ensure_synced"].assert_not_called()

    def test_reboot_loop_is_left_stopped(self):
        self.m.run_async = mock.Mock()
        self.m.sessions["1"] = {}
        self.m.run_logged = lambda iid, work: work()
        with mock.patch.object(self.m, "_stop_reason", return_value="reboot"), \
                mock.patch.object(self.m, "_restart", side_effect=lambda iid: self.m.transient.pop(iid)) as restart, \
                mock.patch.object(self.m, "_stop") as stop, \
                mock.patch.object(watcher, "lxc_state", return_value="STOPPED"):
            for _ in range(4):
                self.m.known["1"] = "RUNNING"
                self.m._on_observed("1", "STOPPED")
        self.assertEqual(restart.call_count, 3)                        # then it's a loop: left stopped
        stop.assert_called_once_with("1")
        self.m.StateChanged.assert_called_once_with("1", "STOPPED")   # the session quits
        self.m.InstanceFailed.assert_called_once_with("1", "loop", "")

    def test_one_android_reboot_restarts_once(self):
        """Android's reboot request and the watcher seeing its container stop are the same reboot."""
        self.m.sessions["1"] = {}
        queued = []
        self.m.run_logged = lambda iid, work: queued.append(work)
        with mock.patch.object(self.m, "_stop_reason", return_value="reboot"):
            self.m.on_hw_event("1", "reboot")
            self.m.known["1"] = "RUNNING"
            self.m._on_observed("1", "STOPPED")       # the stop the reboot made
        self.assertEqual(len(queued), 1)
        self.m.transient.clear()
        with mock.patch.object(self.m, "_stop_reason", return_value="reboot"):      # the other way round
            self.m.known["1"] = "RUNNING"
            self.m._on_observed("1", "STOPPED")
            self.m.on_hw_event("1", "reboot")
        self.assertEqual(len(queued), 2)

    def test_deleted_instance_is_ignored_by_on_observed(self):
        with mock.patch.object(watcher, "list_ids", return_value=[]):
            self.m._on_observed("1", "STOPPED")
        self.assertNotIn("1", self.m.known)
        self.m.StateChanged.assert_not_called()


class SecondDaemonTest(unittest.TestCase):
    def test_a_second_daemon_leaves_before_touching_anything(self):
        with mock.patch.object(main.os, "geteuid", return_value=0), mock.patch.object(main.os, "makedirs"), \
                mock.patch.object(main, "_setup_logging"), \
                mock.patch.object(main.stock, "check_version", return_value=""), \
                mock.patch.object(main.dbus.mainloop.glib, "DBusGMainLoop"), \
                mock.patch.object(main.dbus.mainloop.glib, "threads_init"), \
                mock.patch.object(main.dbus, "SystemBus"), \
                mock.patch.object(main.dbus.service, "BusName",
                                  side_effect=main.dbus.exceptions.NameExistsException("taken")), \
                mock.patch.object(main, "Manager") as manager_cls, mock.patch.object(main, "log"):
            self.assertEqual(main.main(), 1)
        manager_cls.assert_not_called()             # no reconcile, no helpers, no network


class CastTickTest(unittest.TestCase):
    """The relay runs while a running device has Cast to TVs on; the firewall follows."""

    def setUp(self):
        self.m = manager()
        self.m.net = mock.Mock()
        self.m.net.cfg.gateway, self.m.net.cfg.network = "192.168.241.1", "192.168.241.0/24"
        self.m.net.ip_for.side_effect = lambda inst: "192.168.241.1" + inst.id
        self.settings = {"1": "on", "2": "off"}
        load = mock.patch.object(watcher.Instance, "load",
                                 side_effect=lambda iid: mock.Mock(id=iid, get=lambda k: self.settings[iid]))
        load.start()
        self.addCleanup(load.stop)
        relay_cls = mock.patch.object(watcher.cast, "CastRelay")
        self.relay_cls = relay_cls.start()
        self.addCleanup(relay_cls.stop)
        self.relay = self.relay_cls.return_value
        self.relay.bridge_addr = "192.168.241.1"
        self.relay.found.return_value = ("192.168.86.30",)

    def test_start_follow_and_stop(self):
        self.m._cast_tick({"2"})                                    # nobody casts
        self.relay_cls.assert_not_called()
        self.m.net.set_cast.assert_called_with((), ())
        self.m._cast_tick({"1", "2"})                               # #1 started with Cast on
        self.relay.start.assert_called_once_with({"192.168.241.11"})
        self.m.net.set_cast.assert_called_with({"192.168.241.11"}, ("192.168.86.30",))
        self.settings["2"] = "on"                                   # switched on while running
        self.m._cast_tick({"1", "2"})
        self.relay.set_devices.assert_called_with({"192.168.241.11", "192.168.241.12"})
        self.m._cast_tick(set())                                    # both stopped
        self.relay.stop.assert_called_once()
        self.assertIsNone(self.m.cast_relay)
        self.m.net.set_cast.assert_called_with((), ())

    def test_a_relay_that_can_t_listen_is_tried_again_later(self):
        self.relay.start.side_effect = OSError("Address already in use")
        with mock.patch.object(watcher, "log"):
            self.m._cast_tick({"1"})
            self.m._cast_tick({"1"})                                # not straight away
        self.assertEqual(self.relay.start.call_count, 1)
        self.m.net.set_cast.assert_called_with((), ())


class SessionTest(unittest.TestCase):
    def test_dead_session_cancels_its_watch(self):
        m = manager()
        m.bus = mock.Mock()
        m.run_async = mock.Mock()
        m._attach_session("1", 1000, {}, ":1.5")
        watch = m.bus.watch_name_owner.return_value
        m.bus.watch_name_owner.call_args.args[1]("")    # the session's bus name went away
        watch.cancel.assert_called_once()
        self.assertNotIn("1", m.sessions)
        m.run_async.assert_called_once()

    def test_reboot_closes_the_old_keyboard_fifo(self):
        m = manager()
        r, w = os.pipe()
        self.addCleanup(os.close, r)
        m.key_fds["1"] = w
        m.sessions["1"] = {"session": {}, "uid": 1000}
        for name in ("net", "stop_helper", "start_helper", "set_transient", "hosts", "images_in_use"):
            setattr(m, name, mock.Mock())
        with mock.patch.object(main.Instance, "load"), mock.patch.object(lifecycle, "container"):
            m._restart("1")
        self.assertNotIn("1", m.key_fds)
        self.assertRaises(OSError, os.fstat, w)

    def test_a_restart_during_the_first_boot_finishes_it_again(self):
        """A clone's identity reset and the set-up marking wait for a boot the restart ended."""
        m = manager()
        m.sessions["1"] = {"session": {}, "uid": 1000}
        for name in ("net", "stop_helper", "start_helper", "set_transient", "hosts", "images_in_use",
                     "_after_start"):
            setattr(m, name, mock.Mock())
        with mock.patch.object(main.Instance, "load") as load, mock.patch.object(lifecycle, "container"):
            m._restart("1")
        m._after_start.assert_called_once_with(load.return_value)

    def test_helper_of_a_stopped_container_is_not_restarted(self):
        m = manager()
        p = mock.Mock(returncode=0)
        m.helpers["1"], m.known["1"] = p, "RUNNING"     # the watcher hasn't seen the stop yet
        m.start_helper = mock.Mock()
        with mock.patch.object(helpers, "lxc_state", return_value="STOPPED"), mock.patch.object(helpers, "log"):
            m._helper_exited("1", p, 60)
        m.start_helper.assert_not_called()
        self.assertNotIn("1", m.helpers)

    def test_deleted_instance_gets_no_disk_figure_back(self):
        m = manager()
        inst = types.SimpleNamespace(id="3", index=3, dir="/nonexistent")
        du = threading.Event()

        def run(*a, **kw):
            du.wait(5)
            return types.SimpleNamespace(stdout="123\t/x\n123\ttotal\n")
        with mock.patch.object(status.subprocess, "run", run):
            m.disk_used(inst)
            m.disk.pop("3")                         # _delete, while du runs
            du.set()
            next(t for t in threading.enumerate() if t.name == "du-3").join(5)
        self.assertNotIn("3", m.disk)


class CreateTest(unittest.TestCase):
    def test_leftover_directory_keeps_its_number(self):
        m = manager()
        with tempfile.TemporaryDirectory() as d, mock.patch.object(main.paths, "INSTANCES_DIR", d), \
                mock.patch.object(creating, "allocate_index", side_effect=StopIteration) as alloc:
            for n in ("0", "1"):                # 1: a delete that failed half-way, no instance.cfg
                os.mkdir(os.path.join(d, n))
            with self.assertRaises(StopIteration):
                m._create_from(1000, {}, "", None, True)
        self.assertEqual(sorted(alloc.call_args.args[0]), [0, 1])

    def test_a_retired_android_makes_no_new_device(self):
        m = manager()
        with mock.patch.object(m, "_new_instance") as new:
            with self.assertRaises(creating.Error) as e:
                m._create_from(1000, {"android": "11"}, "", None, True)
            self.assertIn("no longer offered", str(e.exception))
            new.assert_not_called()
            # a copy of a device that runs it still runs it
            with mock.patch.object(m, "_from_source", return_value=({}, {}, "11", True)):
                m._create_from(1000, {}, "1", "/src", True)
            new.assert_called_once()


class NewDeviceTest(unittest.TestCase):
    """A new device is a portrait Pixel 7, as setup's first, unless its creator says otherwise;
    a clone stays what its source is."""

    def test_a_fresh_device(self):
        settings, *_ = manager()._from_source("", 1000)
        self.assertEqual(settings, {"width": "720", "height": "1600", "dpi": "320", "device_model": "pixel_7"})
        settings["width"] = "1"                     # each create gets its own copy
        self.assertEqual(creating.NEW_DEVICE["width"], "720")

    def test_the_creators_choices_win(self):
        settings, props, *_ = manager()._from_source("", 1000)
        creating._apply_options({"width": "1280", "height": "720", "device_model": "waydroid"}, settings, props, 1000)
        self.assertEqual((settings["width"], settings["height"], settings["dpi"], settings["device_model"]),
                         ("1280", "720", "320", "waydroid"))

    def test_a_clone_keeps_its_sources_size(self):
        src = mock.Mock(cfg={"instance": {"name": "Old", "android": "13"}, "properties": {}})
        with mock.patch.object(creating.Instance, "load", return_value=src):
            settings, *_ = manager()._from_source("1", 1000)
        self.assertNotIn("width", settings)         # as its source: the old default, 1280x720


class RotationTest(unittest.TestCase):
    def test_gone_reader_ends_the_watch_without_more_output(self):
        real = subprocess.Popen
        procs = []

        def fake(cmd, **kw):        # Android's loop: one rotation, then nothing changes
            procs.append(real(["sh", "-c", "echo 1; exec sleep 30"], **kw))
            return procs[-1]
        r, w = os.pipe()
        inst = types.SimpleNamespace(id="1", container="plm-1")
        with mock.patch.object(rotation, "lxc_state", return_value="RUNNING"), \
                mock.patch.object(rotation.subprocess, "Popen", fake):
            t = threading.Thread(target=rotation.watch_rotation, args=(inst, w), daemon=True)
            t.start()
            self.assertEqual(os.read(r, 16), b"1\n")
            os.close(r)
            t.join(5)
        self.assertFalse(t.is_alive())
        self.assertIsNotNone(procs[0].poll())


class HostFirewallSyncTest(unittest.TestCase):
    RULESET = {"nftables": [
        {"chain": {"family": "inet", "table": "filter", "name": "forward", "handle": 2, "type": "filter",
                   "hook": "forward", "prio": 0, "policy": "drop"}},
    ]}

    def sync(self, consent, ruleset=RULESET):
        from palemu.daemon import network
        net = network.Network.__new__(network.Network)
        net.cfg = types.SimpleNamespace(bridge="plm0")
        net.blockers = ["stale"]
        calls = []
        with tempfile.TemporaryDirectory() as d, mock.patch.object(network.paths, "RUN_DIR", d), \
                mock.patch.object(network, "nft_ruleset", return_value=ruleset), \
                mock.patch.object(network, "firewall_consent", return_value=consent), \
                mock.patch.object(network, "run", side_effect=lambda cmd, **_kw: calls.append(cmd)):
            with open(os.path.join(d, "network_up"), "w") as f:
                f.write("iptables-nft\n")
            net.sync_firewall()
        return net.blockers, calls

    def test_our_old_rules_go_first_and_blockers_are_noted(self):
        blockers, calls = self.sync("ask")
        self.assertEqual(calls, [["sh", main.paths.NET_SCRIPT, "close-firewall"]])
        self.assertEqual(blockers, [("inet", "filter", "forward", "forward")])

    def test_allowed_opens_the_chain(self):
        blockers, calls = self.sync("allow")
        self.assertEqual(blockers, [])
        self.assertEqual(calls[0][-1], "close-firewall")
        self.assertEqual([c[6:8] for c in calls[1:]], [["iifname", '"plm0"'], ["oifname", '"plm0"']])

    def test_without_nft_nothing_runs(self):
        self.assertEqual(self.sync("allow", ruleset=None), ([], []))


class LxcStateTest(unittest.TestCase):
    def test_a_failed_lxc_info_is_unknown_not_stopped(self):
        from palemu.daemon import util
        bad = mock.Mock(stdout="", returncode=1)
        with mock.patch.object(util, "run", return_value=bad), mock.patch.object(util.time, "sleep"), \
                mock.patch.object(util.os.path, "exists", return_value=True):
            self.assertEqual(util.lxc_state("1"), "UNKNOWN")
        with mock.patch.object(util, "run", side_effect=OSError("fork")), mock.patch.object(util.time, "sleep"):
            self.assertEqual(util.lxc_state("1"), "UNKNOWN")
        with mock.patch.object(util, "run", return_value=bad), mock.patch.object(util.time, "sleep"), \
                mock.patch.object(util.os.path, "exists", return_value=False):
            self.assertEqual(util.lxc_state("1"), "STOPPED")       # never started: no container
        with mock.patch.object(util, "run", side_effect=[bad, mock.Mock(stdout="RUNNING\n")]), \
                mock.patch.object(util.time, "sleep"), mock.patch.object(util.os.path, "exists", return_value=True):
            self.assertEqual(util.lxc_state("1"), "RUNNING")       # a retry that answers


if __name__ == "__main__":
    unittest.main()
