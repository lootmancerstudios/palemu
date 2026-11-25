# SPDX-License-Identifier: GPL-3.0-or-later
import os
import socket
import tempfile
import unittest
from unittest import mock

from palemu import controlmap as cm
from palemu import syncgroup
from palemu.session import wlproto as P
from palemu.session.proxy import common
from palemu.session.wlproto import msg, parse
from tests.unit.test_proxy import KBD, LSUB, PTR, S, SEAT, V0, Harness, args, fixed, wp

TOUCH = 40
SPACE = 57


def window(h, iid):
    h.s.cfg.id = iid
    h.setup_globals()
    h.create_window()
    h.req(msg(V0, P.WP_VIEWPORT_SET_DESTINATION, "ii", 1280, 720), msg(LSUB, P.WL_SUBSURFACE_SET_POSITION, "ii", 0, 0))
    h.req(msg(S, P.WL_SURFACE_COMMIT))
    h.ev(msg(SEAT, 0, "u", 3))
    h.req(msg(SEAT, P.WL_SEAT_GET_TOUCH, "n", TOUCH))
    h.s.cfg.sync_members = ["3", "4"]
    return h


class SyncTest(unittest.TestCase):
    def setUp(self):
        self.sent = []
        self.lead = window(Harness(zoom="50"), "3")
        self.lead.s.cfg.sync_send = self.sent.append
        self.follow = window(Harness(zoom="50"), "4")
        self.lead.ev(msg(KBD, P.WL_KEYBOARD_EV_ENTER, "uoa", 1, S, b""))      # the leader has focus
        self.addCleanup(common.FOCUSED.clear)

    def replay(self):
        out = []
        for line in self.sent:
            words = line.split()
            self.assertEqual(words[:2], ["sync", "3"])
            self.follow.s.sync_apply(words[2:])
            out += parse(bytes(self.follow.s2c.out))
            self.follow.s2c.out.clear()
        self.sent.clear()
        return out

    def test_left_button_drags_become_touches_on_followers(self):
        lead = self.lead
        lead.ev(msg(PTR, P.WL_POINTER_EV_ENTER, "uoff", 5, S, fixed(320.0), fixed(90.0)),
                msg(PTR, P.WL_POINTER_EV_BUTTON, "uuuu", 6, 0, P.BTN_LEFT, 1),
                msg(PTR, P.WL_POINTER_EV_MOTION, "uff", 0, fixed(330.0), fixed(90.0)),
                msg(PTR, P.WL_POINTER_EV_BUTTON, "uuuu", 7, 0, P.BTN_LEFT, 0))
        self.assertEqual([line.split()[2] for line in self.sent], ["down", "move", "up"])
        out = self.replay()
        down = [args(p, "uuoiff") for o, op, p in out if op == P.WL_TOUCH_EV_DOWN][0]
        self.assertAlmostEqual(P.fixed_to_float(down[4]), 640.0, delta=1)    # same spot, 50% zoom
        self.assertAlmostEqual(P.fixed_to_float(down[5]), 180.0, delta=1)
        self.assertEqual([op for o, op, p in out if o == TOUCH].count(P.WL_TOUCH_EV_UP), 1)
        self.assertEqual(self.follow.s.fingers, {})

    def test_keys_and_controls_reach_followers(self):
        lead = self.lead
        lead.s.ctl_profile = [cm.Control("tap", 0.25, 0.5, key=SPACE)]
        lead.s._controls_index()
        lead.ev(msg(KBD, P.WL_KEYBOARD_EV_KEY, "uuuu", 2, 0, SPACE, 1))     # a control: its finger goes
        lead.ev(msg(KBD, P.WL_KEYBOARD_EV_KEY, "uuuu", 3, 0, 30, 1))        # A: a key
        self.assertEqual([line.split()[2] for line in self.sent], ["down", "key"])
        out = self.replay()
        self.assertEqual(len([1 for o, op, p in out if op == P.WL_TOUCH_EV_DOWN]), 1)
        keys = [args(p, "uuuu")[2:] for o, op, p in out if o == KBD and op == P.WL_KEYBOARD_EV_KEY]
        self.assertEqual(keys, [[30, 1]])
        ops = [op for o, op, p in out if o == KBD]
        self.assertEqual(ops, [P.WL_KEYBOARD_EV_ENTER, P.WL_KEYBOARD_EV_KEY, 2])   # focus for the key alone

    def test_nothing_is_sent_without_focus_or_a_group(self):
        lead = self.lead
        lead.s.cfg.sync_members = ["3"]
        lead.ev(msg(KBD, P.WL_KEYBOARD_EV_KEY, "uuuu", 2, 0, 30, 1))
        self.assertEqual(self.sent, [])
        lead.s.cfg.sync_members = ["3", "4"]
        lead.ev(msg(KBD, 2, "uo", 3, S))                                     # focus goes
        lead.ev(msg(KBD, P.WL_KEYBOARD_EV_KEY, "uuuu", 4, 0, 30, 1))
        self.assertEqual(self.sent, [])

    def test_leaving_the_group_lifts_the_leader_s_fingers(self):
        self.follow.s.sync_apply(["down", "f8", "0.5", "0.5"])
        self.assertEqual(list(self.follow.s.fingers), [("sync", "f8")])
        self.follow.s.cfg.sync_members = []
        self.follow.s.sync_changed()
        self.assertEqual(self.follow.s.fingers, {})

    def test_proxy_takes_sync_lines_from_members_only(self):
        f = self.follow.s
        proxy = wp.Proxy("", "", f.cfg)
        f.cfg.sync_members = ["3", "4"]           # the proxy read no group file
        proxy.conns = [mock.Mock(session=f)]
        proxy.control_lines([b"sync 9 down f8 0.5 0.5"], user=True)        # not in the group
        proxy.control_lines([b"sync 3 down f8 0.5 0.5"], user=False)       # not the user's socket
        self.assertEqual(f.fingers, {})
        proxy.control_lines([b"sync 3 down f8 0.5 0.5"], user=True)
        self.assertEqual(list(f.fingers), [("sync", "f8")])


class GroupFileTest(unittest.TestCase):
    def setUp(self):
        self.run = tempfile.TemporaryDirectory()
        self.addCleanup(self.run.cleanup)
        p = mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": self.run.name})
        p.start()
        self.addCleanup(p.stop)

    def test_write_read_and_tell_windows(self):
        os.makedirs(os.path.join(self.run.name, "palemu", "2"))
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        sock.bind(syncgroup.control_path("2"))
        self.addCleanup(sock.close)
        self.assertEqual(syncgroup.write(["2", "5", "2", "x"]), ["2", "5"])
        self.assertEqual(syncgroup.read(), ["2", "5"])
        self.assertEqual(oct(os.stat(syncgroup.group_path()).st_mode & 0o777), "0o600")
        self.assertEqual(sock.recv(100), b"sync reload\n")
        syncgroup.write([])
        self.assertEqual(syncgroup.read(), [])
        self.assertEqual(sock.recv(100), b"sync reload\n")                 # old members hear it too

    def test_a_group_of_one_ends_with_its_session(self):
        syncgroup.write(["2", "5"])
        self.assertFalse(syncgroup.drop_alone("2"))                        # others are in it: kept
        self.assertEqual(syncgroup.read(), ["2", "5"])
        syncgroup.write(["2"])
        self.assertFalse(syncgroup.drop_alone("5"))                        # not this device's
        self.assertTrue(syncgroup.drop_alone("2"))
        self.assertEqual(syncgroup.read(), [])
        self.assertFalse(syncgroup.drop_alone("2"))                        # no group: nothing to do


if __name__ == "__main__":
    unittest.main()
