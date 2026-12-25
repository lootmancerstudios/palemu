# SPDX-License-Identifier: GPL-3.0-or-later
"""The daemon after something went wrong: a damaged device, a deletion or a boot cut short, a DNS
server in the way. The other devices work on, and nothing is removed on a guess."""
import errno
import os
import shutil
import socket
import tempfile
import types
import unittest
from unittest import mock

from palemu import files, paths, schema
from palemu.daemon import container, creating, lifecycle, network, storage, util, watcher
from palemu.daemon.errors import Error
from palemu.instance import Instance, list_ids

from .test_daemon import manager


class Devices(unittest.TestCase):
    """Devices on disk in a temporary folder; no container runs unless a test says so."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.states = {}
        state = lambda iid: self.states.get(iid, "STOPPED")         # noqa: E731
        for name in ("INSTANCES_DIR", "LXC_PATH", "RUN_DIR"):
            d = os.path.join(self.tmp, name)
            os.mkdir(d)
            self.patch(paths, name, d)
        for m in (watcher, container, creating, lifecycle):
            self.patch(m, "lxc_state", state)
        for m in (watcher, creating):
            self.patch(m, "active_ids", lambda: {i for i, s in self.states.items() if s != "STOPPED"})
        self.patch(watcher.GLib, "idle_add", mock.Mock())
        self.patch(watcher.binder, "ensure_binderfs", mock.Mock())
        self.patch(watcher.rootfs, "guard_data", mock.Mock())
        self.m = manager()
        self.m.refresh_names, self.m.refresh_hosts = mock.Mock(), mock.Mock()
        self.m.start_helper = mock.Mock()
        self.m.net.ip_for.side_effect = lambda inst: "10.0.0.{}".format(10 + inst.index)

    def patch(self, target, name, value):
        p = mock.patch.object(target, name, value)
        p.start()
        self.addCleanup(p.stop)

    def device(self, iid) -> Instance:
        inst = Instance.new(iid, int(iid), 1000, "", {}, {})
        inst.save()
        os.makedirs(os.path.join(inst.data_dir, "app"), exist_ok=True)
        return inst

    def damage(self, iid, text=""):
        with open(self.device(iid).cfg_path, "w") as f:
            f.write(text)


class DamagedTest(Devices):
    def test_every_kind_of_damage_reads_the_same(self):
        for text in ("", "[instance]\n", "[instance]\nindex = x\n", "[instance]\nindex = 1\nindex = 2\n",
                     "[instance]\nindex = 1\nfoo\n = x\n", "index = 1\n", "[instance]\nindex = 99999\n"):
            with self.subTest(text=text):
                self.damage("1", text)
                with self.assertRaisesRegex(ValueError, "#1 are damaged"):
                    Instance.load("1")
                with self.assertRaisesRegex(Error, "#1 are damaged"):
                    self.m.load("1")

    def test_the_other_devices_stay_and_its_number_too(self):
        self.device("1")
        self.damage("2")
        self.damage("3", "[instance]\nindex = 3\n")          # no owner
        self.device("4")
        self.m.caller = lambda sender: 1000
        self.m.ensure_stock_instance = mock.Mock()
        self.m.info = lambda inst: {"id": inst.id}
        with self.assertLogs(watcher.log, "ERROR") as logged:
            for _ in range(3):
                self.assertEqual([d["id"] for d in self.m.List(":1.2")], ["1", "4"])
        self.assertEqual(len(logged.output), 2)             # each told once, not at every List
        self.assertEqual([ip for _mac, ip in self.m.hosts()], ["10.0.0.11", "10.0.0.14"])
        self.assertFalse(self.m.at_user_limit(1000))
        with mock.patch.object(creating, "allocate_index", side_effect=StopIteration) as alloc, \
                self.assertRaises(StopIteration):
            self.m._new_instance(1000, {}, {}, "CLONING", None)
        self.assertEqual(sorted(alloc.call_args.args[0]), [1, 2, 3, 4])

    def test_a_device_whose_info_fails_doesn_t_hide_the_others(self):
        self.device("1")
        self.device("2")
        self.m.caller = lambda sender: 1000
        self.m.ensure_stock_instance = mock.Mock()
        self.m.info = lambda inst: {"id": inst.id} if inst.id == "2" else {}["gone"]
        with self.assertLogs(watcher.log, "ERROR"):
            self.assertEqual(self.m.List(":1.2"), [{"id": "2"}])

    def test_the_daemon_comes_up(self):
        self.damage("1")
        self.device("2")
        self.states["2"] = "RUNNING"
        with self.assertLogs(watcher.log, "ERROR"):
            self.m.reconcile()
        self.assertEqual(self.m.known, {"2": "RUNNING"})
        self.m.net.ensure_up.assert_called_once_with([("02:57:44:4d:00:02", "10.0.0.12")])
        self.assertTrue(os.path.isdir(paths.instance_dir("1") + "/data/app"))

    def test_the_network_stays_for_a_damaged_device_that_runs(self):
        self.damage("1")
        self.states["1"] = "RUNNING"
        with self.assertLogs(watcher.log, "ERROR"):
            self.m.reconcile()
        self.m.net.ensure_down.assert_not_called()

    def test_the_watcher_goes_on_to_the_next_device(self):
        for iid in ("1", "2"):
            self.device(iid)
            self.states[iid] = "RUNNING"
        self.m.known.update({"1": "RUNNING", "2": "RUNNING"})
        self.states["2"] = "STOPPED"
        with mock.patch.object(self.m, "_share_tick", side_effect=RuntimeError("boom")), \
                self.assertLogs(watcher.log, "ERROR"):
            self.m._watch_tick(2)
        watcher.GLib.idle_add.assert_called_once_with(self.m._on_observed, "2", "STOPPED")


class DurableTest(unittest.TestCase):
    def test_a_config_reaches_the_disk_before_its_name(self):
        steps, replace = [], os.replace
        with tempfile.TemporaryDirectory() as d, mock.patch.object(paths, "INSTANCES_DIR", d), \
                mock.patch.object(files.os, "fsync", lambda fd: steps.append(
                    os.path.relpath(os.readlink("/proc/self/fd/{}".format(fd)), os.path.realpath(d)))), \
                mock.patch.object(files.os, "replace", lambda *a: (steps.append("replace"), replace(*a))):
            Instance.new("1", 1, 1000, "", {}, {}).save()
        self.assertEqual(steps, ["1/instance.cfg.tmp", "replace", "1"])


class DeletionTest(Devices):
    def setUp(self):
        super().setUp()
        self.patch(storage, "umount_tree", mock.Mock())
        self.m._stop = mock.Mock()

    def cut_short(self, inst, gone):
        """A power cut once `gone` was removed."""
        def rm(cmd, **_kw):
            if cmd[-1] == inst.dir:
                gone()
                raise KeyboardInterrupt
        with mock.patch.object(storage, "run", side_effect=rm), self.assertRaises(KeyboardInterrupt):
            self.m._delete(inst.id)

    def test_finished_at_the_next_start_whichever_files_went_first(self):
        for name, gone in (("the config", lambda i: os.unlink(i.cfg_path)),
                           ("the data", lambda i: shutil.rmtree(i.data_dir))):
            with self.subTest(gone_first=name):
                inst = self.device("1")
                self.device("2")
                self.cut_short(inst, lambda: gone(inst))        # noqa: B023
                self.assertTrue(os.path.isdir(inst.dir))
                with self.assertLogs(watcher.log, "WARNING") as logged:
                    self.m.reconcile()
                self.assertEqual(len(logged.output), 1)
                self.assertEqual(os.listdir(paths.INSTANCES_DIR), ["2"])

    def test_a_half_deleted_device_doesn_t_start(self):
        inst = self.device("1")
        self.cut_short(inst, lambda: shutil.rmtree(inst.data_dir))
        with mock.patch.object(container, "start") as start, self.assertRaisesRegex(Error, "half deleted"):
            self.m._start("1", 1000, {}, ":1.2")
        start.assert_not_called()
        self.m._delete("1")                                     # but can be deleted again
        self.assertEqual(os.listdir(paths.INSTANCES_DIR), [])

    def test_a_container_that_stays_up_keeps_everything(self):
        inst = self.device("1")
        for state in ("RUNNING", "FROZEN", "UNKNOWN"):
            self.states["1"] = state
            with self.subTest(state=state), self.assertRaisesRegex(Error, "didn't stop"):
                self.m._delete("1")
        self.states.clear()
        self.m.reconcile()                                      # nor does it go by itself later
        self.assertTrue(os.path.isdir(os.path.join(inst.data_dir, "app")))
        self.assertEqual(os.listdir(paths.INSTANCES_DIR), ["1"])

    def test_a_container_nobody_can_read_isn_t_in_the_way(self):
        self.device("1")
        self.patch(creating, "lxc_state", lambda iid: "UNKNOWN")        # damaged, and not running
        self.m._delete("1")
        self.assertEqual(os.listdir(paths.INSTANCES_DIR), [])

    def test_a_full_disk_is_no_reason_not_to_delete(self):
        self.device("1")
        with mock.patch.object(storage, "write_atomic", side_effect=OSError(errno.ENOSPC, "full")), \
                self.assertLogs(storage.log, "WARNING"):
            self.m._delete("1")
        self.assertEqual(os.listdir(paths.INSTANCES_DIR), [])

    def test_an_old_mark_isn_t_the_next_device_s(self):
        with open(storage.delete_mark("1"), "w"):
            pass
        self.m.check_android = mock.Mock()
        with mock.patch.object(creating.images, "latest", return_value="13-1"), \
                mock.patch.object(creating, "stock_waydroid_cfg", return_value={}), \
                mock.patch.object(creating.rootfs, "ensure_dirs"), mock.patch.object(creating.rootfs, "guard_data"):
            self.assertEqual(self.m._new_instance(1000, {}, {}, "CLONING", None), "1")
        self.m.reconcile()
        self.assertEqual(list_ids(), ["1"])

    def test_a_folder_without_a_config_is_told_of_and_left(self):
        os.makedirs(paths.instance_dir("3") + "/data")
        os.makedirs(paths.instance_dir("4"))                    # a create that failed: nothing in it
        with self.assertLogs(watcher.log, "WARNING") as logged:
            self.m.reconcile()
        self.assertEqual(len(logged.output), 1)
        self.assertIn("3 has no instance.cfg", logged.output[0])
        self.assertEqual(os.listdir(paths.INSTANCES_DIR), ["3"])

    def test_a_clone_that_can_t_be_removed_doesn_t_keep_the_daemon_down(self):
        inst = self.device("1")
        inst.cfg["instance"]["incomplete"] = "true"
        inst.save()
        self.device("2")
        with mock.patch.object(storage, "run", side_effect=util.CommandError("rm failed")), \
                self.assertLogs(watcher.log, "ERROR"):
            self.m.reconcile()
        self.assertEqual(self.m.known, {"2": "STOPPED"})


class BootTest(Devices):
    """What follows Android's boot is seen to by the daemon that is there when it boots."""

    def adopt(self, pending):
        inst = self.device("1")
        self.states["1"] = "RUNNING"
        if pending:
            os.makedirs(paths.staging_dir("1"))
            files.write_atomic(container.boot_mark(inst), "")
        self.m._after_start = mock.Mock()
        with mock.patch.object(container, "follow_boot") as follow:
            self.m.reconcile()
        return follow, self.m._after_start

    def test_a_device_still_booting_when_the_daemon_restarted(self):
        for f in self.adopt(pending=True):
            f.assert_called_once()

    def test_a_device_that_had_it_is_left_alone(self):
        for f in self.adopt(pending=False):
            f.assert_not_called()

    def test_the_mark_goes_once_it_is_done(self):
        inst = self.device("1")
        os.makedirs(paths.staging_dir("1"))
        for booted in (False, True):
            files.write_atomic(container.boot_mark(inst), "")
            with mock.patch.object(container, "attach"), mock.patch.object(container, "hide_emulator_props"), \
                    mock.patch.object(container, "wait_boot", return_value=booted):
                container.finish_boot(inst)
            self.assertEqual(container.boot_pending(inst), not booted)

    def test_a_pause_while_booting_only_makes_it_wait(self):
        states = ["RUNNING"] + ["FROZEN"] * 50 + ["RUNNING"] * 2
        clock = [1000.0]
        answers = iter(["", "", "1\n"])
        with mock.patch.object(container, "lxc_state", lambda _i: states.pop(0)), \
                mock.patch.object(container, "attach", lambda *a, **k: types.SimpleNamespace(stdout=next(answers))), \
                mock.patch.object(container.time, "time", lambda: clock[0]), \
                mock.patch.object(container.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s)):
            self.assertTrue(container.wait_boot(mock.Mock(id="1"), timeout=10))


class DnsPortTest(unittest.TestCase):
    def listener(self, addr, reuse):
        """A DNS server: UDP and TCP on one port, as dnsmasq and others open them."""
        for _ in range(20):
            tcp = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self.addCleanup(tcp.close)
            self.addCleanup(udp.close)
            for s in (tcp, udp):
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, reuse)
            tcp.bind((addr, 0))
            try:
                udp.bind(tcp.getsockname())
            except OSError:
                continue
            tcp.listen()
            return tcp.getsockname()[1]
        self.fail("no port free for both")

    def test_a_server_on_every_address_is_in_the_way_one_on_its_own_isn_t(self):
        for addr, reuse, taken in (("0.0.0.0", 0, True), ("0.0.0.0", 1, True), ("127.0.0.53", 1, False)):
            with self.subTest(addr=addr, reuse=reuse), \
                    mock.patch.object(network, "DNS_PORT", self.listener(addr, reuse)):
                self.assertEqual(network.dns_port_taken("127.0.0.1"), taken)

    def test_only_a_port_in_use_counts(self):
        with mock.patch.object(network.socket.socket, "bind", side_effect=PermissionError(errno.EACCES, "no")):
            self.assertFalse(network.dns_port_taken("127.0.0.1"))

    def bring_up(self, taken):
        net = network.Network.__new__(network.Network)
        net.cfg = mock.Mock(auto=False, gateway="10.0.0.1", overlapping_routes=lambda: [], env_file_text=lambda: "")
        net.lock, net.cast = mock.MagicMock(), ((), ())
        net.is_up, net.write_hosts, net.sync_firewall = lambda: False, mock.Mock(), mock.Mock()
        net._dnsmasq_stop, net._dnsmasq_start, net._env = mock.Mock(), mock.Mock(), dict
        with tempfile.TemporaryDirectory() as d, mock.patch.object(paths, "NET_ENV_FILE", d + "/net.env"), \
                mock.patch.object(network, "run"), mock.patch.object(network, "dns_port_taken", return_value=taken):
            net.ensure_up([])
        return net

    def test_a_start_says_why_there_would_be_no_network(self):
        with self.assertRaisesRegex(RuntimeError, "port 53 is in use by another DNS server"):
            self.bring_up(True)
        self.bring_up(False)._dnsmasq_start.assert_called_once()


class OddBytesTest(unittest.TestCase):
    def test_a_name_that_isn_t_utf8_in_a_command_s_output(self):
        self.assertEqual(util.run(["printf", "caf\\351.txt"]).stdout, "caf\ufffd.txt")

    def test_the_hosts_file_keeps_its_other_lines_byte_for_byte(self):
        real = open
        with tempfile.TemporaryDirectory() as d:
            hosts = os.path.join(d, "hosts")
            with open(hosts, "wb") as f:
                f.write(b"127.0.0.1 localhost # B\xfcro\n")

            def fake(path, *a, **kw):
                return real(hosts if path == "/etc/hosts" else path, *a, **kw)
            with mock.patch.object(network, "open", fake, create=True):
                network.Network.write_names(mock.Mock(), [("10.0.0.11", "palemu-farm")])
            with open(hosts, "rb") as f:
                data = f.read()
        self.assertTrue(data.startswith(b"127.0.0.1 localhost # B\xfcro\n"))
        self.assertIn(b"10.0.0.11 palemu-farm", data)


class PropertyNameTest(unittest.TestCase):
    def test_a_line_break_at_the_end_is_refused(self):
        self.assertEqual(schema.validate_prop("ro.foo", "x"), "x")
        for name in ("ro.foo\n", "ro.foo\nbar", ""):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "invalid property name"):
                schema.validate_prop(name, "x")


if __name__ == "__main__":
    unittest.main()
