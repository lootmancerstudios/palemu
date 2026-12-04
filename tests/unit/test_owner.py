# SPDX-License-Identifier: GPL-3.0-or-later
"""The daemon acts on an instance only for its owner, or for root."""
import os
import tempfile
import threading
import unittest
from unittest import mock

import dbus

from palemu.daemon import errors, main
from palemu.instance import Instance

from .test_daemon import manager, now

ROOT, ALICE, BOB = ":1.10", ":1.11", ":1.12"
UIDS = {ROOT: 0, ALICE: 1000, BOB: 1001}
SESSION_PID = 4242


def kind(e) -> str:
    """The error's kind: the last part of its D-Bus name."""
    return e.get_dbus_name()[len(errors.ERR) + 1:]


class OwnerTest(unittest.TestCase):
    """Instances on disk (in a temporary folder) and a bus that says who each sender is."""

    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        for p in (mock.patch.object(main.paths, "INSTANCES_DIR", d.name),
                  mock.patch.object(main.GLib, "idle_add", side_effect=now)):
            p.start()
            self.addCleanup(p.stop)
        self.m = manager()
        self.m.dbus_info = mock.Mock()
        self.m.dbus_info.GetConnectionUnixUser.side_effect = lambda s: dbus.UInt32(UIDS[s])
        self.m.dbus_info.GetConnectionUnixProcessID.return_value = dbus.UInt32(SESSION_PID)
        self.m._delete, self.m._stop, self.m._start = mock.Mock(), mock.Mock(), mock.Mock()
        self.m._save_config = mock.Mock()
        self.device("0", 1000)      # Alice's stock Waydroid
        self.device("1", 1000)
        self.device("2", 1001)

    def device(self, iid: str, owner) -> Instance:
        inst = Instance.new(iid, int(iid), owner or 0, "", {}, {})
        if owner is None:
            del inst.cfg["instance"]["owner_uid"]
        inst.save()
        return inst

    def call(self, method, *args) -> object:
        """Call an async D-Bus method; its error, or None once it replied."""
        answered, out = threading.Event(), {}
        method(*args, lambda *r: answered.set(), lambda e: (out.update(error=e), answered.set()))
        self.assertTrue(answered.wait(5))
        return out.get("error")

    def start(self, iid, sender, pid=SESSION_PID):
        return self.call(self.m.Start, iid, {"pid": str(pid)}, sender)

    def assertDenied(self, e):
        self.assertIsInstance(e, errors.Error)
        self.assertEqual(e.get_dbus_name(), "com.palemu.Palemu.Error.AccessDenied")


class CheckOwnerTest(OwnerTest):
    def test_another_user_is_refused(self):
        with self.assertRaises(errors.Error) as e:
            self.m.check_owner(Instance.load("1"), 1001)
        self.assertDenied(e.exception)
        self.assertIn("#1 belongs to another user", str(e.exception))

    def test_the_owner_and_root_are_allowed(self):
        self.m.check_owner(Instance.load("1"), 1000)
        self.m.check_owner(Instance.load("1"), 0)
        self.m.check_owner(Instance.load("2"), 0)

    def test_an_instance_of_roots_is_roots_alone(self):
        self.device("3", 0)
        with self.assertRaises(errors.Error) as e:
            self.m.check_owner(Instance.load("3"), 1000)
        self.assertDenied(e.exception)
        self.m.check_owner(Instance.load("3"), 0)

    def test_an_instance_with_no_owner_recorded_is_roots_alone(self):
        self.device("3", None)
        # Not an AccessDenied: reading the missing owner fails. Either way the user is refused.
        with self.assertRaises(Exception):
            self.m.check_owner(Instance.load("3"), 1000)
        self.m.check_owner(Instance.load("3"), 0)

    def test_the_callers_uid_comes_from_the_bus(self):
        inst, uid = self.m._owned("1", ALICE)
        self.assertEqual((inst.id, uid), ("1", 1000))
        self.m.dbus_info.GetConnectionUnixUser.assert_called_with(ALICE)
        with self.assertRaises(errors.Error) as e:
            self.m._owned("1", BOB)
        self.assertDenied(e.exception)

    def test_an_unknown_instance_is_not_found_rather_than_denied(self):
        with self.assertRaises(errors.Error) as e:
            self.m._owned("9", BOB)
        self.assertEqual(kind(e.exception), "NotFound")


class DeleteTest(OwnerTest):
    def test_another_user_cannot_delete(self):
        self.assertDenied(self.call(self.m.Delete, "1", BOB))
        self.m._delete.assert_not_called()
        self.assertEqual(Instance.load("1").owner_uid, 1000)

    def test_the_owner_deletes(self):
        self.assertIsNone(self.call(self.m.Delete, "1", ALICE))
        self.m._delete.assert_called_once_with("1")

    def test_root_deletes_anyones(self):
        self.assertIsNone(self.call(self.m.Delete, "2", ROOT))
        self.m._delete.assert_called_once_with("2")

    def test_stock_waydroid_is_never_deleted(self):
        for sender in (ALICE, ROOT):
            e = self.call(self.m.Delete, "0", sender)
            self.assertEqual(kind(e), "InvalidArgs")
            self.assertIn("stock Waydroid", str(e))
        # its owner is checked first: another user only learns that it isn't theirs
        self.assertDenied(self.call(self.m.Delete, "default", BOB))
        self.m._delete.assert_not_called()


class SetConfigTest(OwnerTest):
    def test_another_user_cannot_change_settings(self):
        self.assertDenied(self.call(self.m.SetConfig, "1", {"zoom": "80"}, BOB))
        self.m._save_config.assert_not_called()
        self.m.ConfigChanged.assert_not_called()
        self.assertNotIn("1", self.m.config_turn)

    def test_the_owner_saves_as_themselves(self):
        self.assertIsNone(self.call(self.m.SetConfig, "1", {"zoom": "80"}, ALICE))
        self.m._save_config.assert_called_once_with("1", {"zoom": "80"}, 1000)
        self.m.ConfigChanged.assert_called_once_with("1")

    def test_root_saves_anyones_as_root(self):
        self.assertIsNone(self.call(self.m.SetConfig, "2", {"zoom": "80"}, ROOT))
        self.m._save_config.assert_called_once_with("2", {"zoom": "80"}, 0)


class StartStopTest(OwnerTest):
    def test_another_user_cannot_start_or_stop(self):
        self.assertDenied(self.start("1", BOB))
        self.assertDenied(self.call(self.m.Stop, "1", BOB))
        self.m._start.assert_not_called()
        self.m._stop.assert_not_called()

    def test_the_owner_starts_and_stops(self):
        self.assertIsNone(self.start("1", ALICE))
        self.m._start.assert_called_once_with("1", 1000, {"pid": str(SESSION_PID)}, ALICE)
        self.assertIsNone(self.call(self.m.Stop, "1", ALICE))
        self.m._stop.assert_called_once_with("1")

    def test_the_owner_starts_only_from_their_own_session(self):
        e = self.start("1", ALICE, pid=SESSION_PID + 1)
        self.assertDenied(e)
        self.assertIn("invalid session pid", str(e))
        self.m._start.assert_not_called()

    def test_root_starts_a_users_instance_as_its_owner(self):
        self.assertIsNone(self.start("2", ROOT, pid=1))
        self.m._start.assert_called_once_with("2", 1001, {"pid": "1"}, ROOT)
        self.assertIsNone(self.call(self.m.Stop, "2", ROOT))
        self.m._stop.assert_called_once_with("2")

    def test_owner_is_checked_again_once_the_lock_is_taken(self):
        with self.m.locks["1"]:
            # a Stop waiting behind a Delete, after which Bob's new device takes the number
            answered, out = threading.Event(), {}
            self.m.Stop("1", ALICE, lambda *r: answered.set(), lambda e: (out.update(error=e), answered.set()))
            self.device("1", 1001)
        self.assertTrue(answered.wait(5))
        self.assertDenied(out.get("error"))
        self.m._stop.assert_not_called()


class StockWaydroidTest(OwnerTest):
    def test_default_names_stock_waydroid(self):
        self.m.info = lambda inst: {"id": inst.id}
        self.assertEqual(self.m.Get("default", ALICE), {"id": "0"})
        with self.assertRaises(errors.Error) as e:
            self.m.Get("default", BOB)
        self.assertDenied(e.exception)

    def test_its_owner_is_the_only_user_who_runs_it(self):
        self.assertDenied(self.start("0", BOB))
        self.m._start.assert_not_called()
        self.assertIsNone(self.start("0", ALICE))
        self.m._start.assert_called_once()


class ListTest(OwnerTest):
    def setUp(self):
        super().setUp()
        self.m.info = lambda inst: {"id": inst.id}
        self.m.ensure_stock_instance = mock.Mock()

    def ids(self, sender) -> list:
        return [d["id"] for d in self.m.List(sender)]

    def test_a_user_sees_only_their_own(self):
        self.assertEqual(self.ids(ALICE), ["0", "1"])
        self.assertEqual(self.ids(BOB), ["2"])

    def test_root_sees_everyones(self):
        self.assertEqual(self.ids(ROOT), ["0", "1", "2"])


class OtherCallsTest(OwnerTest):
    def test_a_users_sync_calls_are_refused_too(self):
        self.m.send_key = mock.Mock()
        self.m.apply_action = mock.Mock()
        for method, args in ((self.m.Get, ("1",)), (self.m.SendKey, ("1", 580)), (self.m.ReportClose, ("1",))):
            with self.subTest(method=method.__name__):
                with self.assertRaises(errors.Error) as e:
                    method(*args, BOB)
                self.assertDenied(e.exception)
        self.m.send_key.assert_not_called()
        self.m.apply_action.assert_not_called()
        self.assertNotIn("1", self.m.last_close)

    def test_cloning_and_exporting_check_the_source(self):
        for f in (lambda: self.m._clone_source("1", 1001, "3"), lambda: self.m._export("1", 1001, -1, -1)):
            with self.assertRaises(errors.Error) as e:
                f()
            self.assertDenied(e.exception)
        self.assertNotIn("1", self.m.transient)

    def test_updating_images_takes_root_or_an_instance(self):
        UIDS[":1.13"] = 1002
        self.addCleanup(UIDS.pop, ":1.13")
        with mock.patch.object(main.images, "update", return_value=[]) as update:
            self.assertDenied(self.call(self.m.UpdateImages, ":1.13"))
            update.assert_not_called()
            for sender in (BOB, ROOT):
                self.assertIsNone(self.call(self.m.UpdateImages, sender))
        self.assertEqual(update.call_count, 2)

    def test_only_root_answers_for_the_host_firewall(self):
        with mock.patch.object(main, "set_firewall_consent") as consent:
            self.assertDenied(self.call(self.m.SetHostFirewall, "allow", ALICE))
            consent.assert_not_called()


if __name__ == "__main__":
    unittest.main()
