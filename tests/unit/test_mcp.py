# SPDX-License-Identifier: GPL-3.0-or-later
import io
import json
import unittest
from unittest import mock

from palemu.mcp import device as dev
from palemu.mcp import tools as mt
from palemu.mcp.protocol import Server, ToolError, text
from palemu.session import wlproto as P
from palemu.session.wlproto import msg
from tests.unit.test_proxy import KBD, LSUB, S, SEAT, V0, Harness, wp

UI_XML = """<?xml version='1.0' encoding='UTF-8' standalone='yes' ?><hierarchy rotation="0">
<node index="0" text="" class="android.widget.FrameLayout" bounds="[0,0][720,1600]" clickable="false">
 <node index="0" text="" class="android.widget.LinearLayout" bounds="[0,0][720,200]" clickable="false"/>
 <node index="1" text="Play Store" content-desc="" resource-id="com.android.launcher3:id/icon"
       class="android.widget.TextView" bounds="[540,1100][700,1300]" clickable="true"/>
 <node index="2" text="" content-desc="Search" class="android.widget.EditText" bounds="[40,100][680,180]"
       clickable="true"/>
 <node index="3" text="hidden" class="android.widget.TextView" bounds="[0,0][0,0]"/>
</node></hierarchy>UI hierchary dumped to: /dev/tty"""


class FakeDaemon:
    def __init__(self, devices):
        self.devices = devices

    def resolve(self, ref):
        if ref not in self.devices:
            from palemu.client import DaemonError
            raise DaemonError("no such instance: " + ref)
        return ref

    def get(self, iid):
        return self.devices[iid]

    def list(self):
        return list(self.devices.values())


def devices(agent="on", state="RUNNING", allowed=None):
    return dev.Devices(allowed, FakeDaemon({"1": {"id": "1", "name": "Rom", "agent": agent, "state": state,
                                                  "android": "13", "width": "720", "height": "1600",
                                                  "adb_host": "palemu-rom-1"}}))


class ProtocolTest(unittest.TestCase):
    def setUp(self):
        def boom(_args):
            raise ToolError("no way")
        self.s = Server({"hello": ("Says hi", {"type": "object"}, lambda a: text("hi " + a.get("who", ""))),
                         "boom": ("Fails", {"type": "object"}, boom)}, "be nice")

    def call(self, **m):
        return self.s.handle(dict(jsonrpc="2.0", **m))

    def test_handshake_list_and_calls(self):
        r = self.call(id=1, method="initialize", params={"protocolVersion": "2025-06-18"})["result"]
        self.assertEqual(r["protocolVersion"], "2025-06-18")
        self.assertIn("tools", r["capabilities"])
        self.assertEqual(r["instructions"], "be nice")
        self.assertEqual(self.call(id=2, method="initialize", params={"protocolVersion": "1999-01-01"})
                         ["result"]["protocolVersion"], "2025-11-25")
        self.assertIsNone(self.call(method="notifications/initialized"))
        names = [t["name"] for t in self.call(id=3, method="tools/list")["result"]["tools"]]
        self.assertEqual(names, ["hello", "boom"])
        r = self.call(id=4, method="tools/call", params={"name": "hello", "arguments": {"who": "you"}})["result"]
        self.assertEqual(r, {"content": [{"type": "text", "text": "hi you"}]})
        r = self.call(id=5, method="tools/call", params={"name": "boom"})["result"]
        self.assertTrue(r["isError"])
        self.assertEqual(r["content"][0]["text"], "no way")
        self.assertEqual(self.call(id=6, method="tools/call", params={"name": "nope"})["error"]["code"], -32602)
        self.assertEqual(self.call(id=7, method="resources/list")["error"]["code"], -32601)

    def test_serve_reads_and_writes_lines(self):
        out = io.StringIO()
        self.s.serve(io.StringIO('{"jsonrpc":"2.0","id":1,"method":"ping"}\nnot json\n\n'), out)
        lines = [json.loads(ln) for ln in out.getvalue().splitlines()]
        self.assertEqual(lines[0], {"jsonrpc": "2.0", "id": 1, "result": {}})
        self.assertEqual(lines[1]["error"]["code"], -32700)


class AccessTest(unittest.TestCase):
    def test_devices_must_be_open_to_agents_allowed_and_running(self):
        self.assertEqual(devices().usable("1")["id"], "1")
        with self.assertRaisesRegex(ToolError, "set agent on"):
            devices(agent="off").usable("1")
        with self.assertRaisesRegex(ToolError, "--devices"):
            devices(allowed={"2"}).usable("1")
        with self.assertRaisesRegex(ToolError, "start_device"):
            devices(state="STOPPED").usable("1")
        self.assertEqual(devices(state="STOPPED").usable("1", running=False)["id"], "1")
        with self.assertRaisesRegex(ToolError, "no such"):
            devices().usable("9")

    def test_read_only_has_no_acting_tools(self):
        everything, looking = mt.build(devices()), mt.build(devices(), read_only=True)
        self.assertIn("tap", everything)
        self.assertNotIn("tap", looking)
        self.assertNotIn("save_macro", looking)
        self.assertIn("screenshot", looking)
        for name in ("delete_device", "shell", "remove_app"):
            self.assertNotIn(name, everything)

    def test_tools_refuse_a_closed_device(self):
        server = Server(mt.build(devices(agent="off")))
        r = server.call("tap", {"device": "1", "x": 1, "y": 1})
        self.assertTrue(r["isError"])
        self.assertIn("doesn't let AI agents", r["content"][0]["text"])


class ScreenTest(unittest.TestCase):
    def test_points_in_screenshot_pixels_or_percent(self):
        d = devices()
        with self.assertRaisesRegex(ToolError, "screenshot first"):
            d.fraction("1", 10, 10, "pixels")
        d.shots["1"] = dev.Shot((720, 1600), (576, 1280))
        self.assertEqual(d.fraction("1", 288, 320, "pixels"), (0.5, 0.25))
        self.assertEqual(d.fraction("1", 50, 25, "percent"), (0.5, 0.25))
        with self.assertRaisesRegex(ToolError, "outside"):
            d.fraction("1", 600, 10, "pixels")

    def test_ui_tree_keeps_useful_elements_in_screenshot_pixels(self):
        elements, screen = dev.ui_elements(UI_XML)
        self.assertEqual(screen, (720, 1600))
        self.assertEqual([(e["text"], e["description"], e["clickable"], e["editable"]) for e in elements],
                         [("Play Store", "", True, False), ("", "Search", True, True)])
        d = devices()
        d.shots["1"] = dev.Shot((720, 1600), (360, 800))
        with mock.patch.object(d, "adb", lambda info, args: UI_XML.encode()):
            rows = d.ui_tree("1", d.usable("1"))
        self.assertEqual(rows[0]["bounds"], (270, 550, 350, 650))
        self.assertEqual(rows[0]["at"], (620 / 720, 1200 / 1600))

    def test_tap_by_text_finds_the_element(self):
        d = devices()
        sent = []
        tools = mt.build(d)
        with mock.patch.object(d, "adb", lambda info, args: UI_XML.encode()), \
                mock.patch.object(d, "send", lambda iid, line: sent.append(line)), \
                mock.patch.object(dev.time, "sleep", lambda s: None):
            tools["tap"][2]({"device": "1", "text": "play"})
        self.assertEqual(sent, ["agent down a {:.5f} {:.5f}".format(620 / 720, 1200 / 1600), "agent up a"])

    def test_typed_text_is_one_quoted_word(self):
        self.assertEqual(dev.ascii_input_text("hi there"), "hi%sthere")
        self.assertEqual(dev.ascii_input_text("it's; rm -rf"), "'it'\"'\"'s;%srm%s-rf'")
        with self.assertRaises(ToolError):
            dev.ascii_input_text("héllo")


class MacroToolsTest(unittest.TestCase):
    def setUp(self):
        self.d, self.sent = devices(), []
        self.d.send = lambda iid, line: self.sent.append(line)
        self.tools = mt.build(self.d)
        self.m = mt.ms.Macro([(0, ["up", "p"])], name="Mine", repeat=2)
        mt.ms.save(self.m)
        self.addCleanup(mt.ms.delete, self.m.id)

    def test_a_repeat_is_for_this_play_only(self):
        for repeat, line in ((None, ""), (2, ""), (0, " loop"), (5, " 5")):
            args = {"device": "1", "macro": "Mine"}
            self.tools["play_macro"][2](args if repeat is None else dict(args, repeat=repeat))
            self.assertEqual(self.sent.pop(), "macro play " + self.m.id + line)
        self.assertEqual(mt.ms.load(self.m.id).repeat, 2)
        with self.assertRaisesRegex(ToolError, "repeat is from"):
            self.tools["play_macro"][2]({"device": "1", "macro": "Mine", "repeat": -1})

    def test_stopping_when_nothing_records_leaves_the_last_macro_alone(self):
        with mock.patch.object(mt.windowcontrol, "read_state", return_value={"recording": False, "saved": self.m.id}):
            with self.assertRaisesRegex(ToolError, "record_macro_start"):
                self.tools["record_macro_stop"][2]({"device": "1", "name": "Other"})
        self.assertEqual((self.sent, mt.ms.load(self.m.id).name), ([], "Mine"))


class WaitForTest(unittest.TestCase):
    def wait(self, answers, **args):
        d, now = devices(), [0.0]
        d.ui_tree = mock.Mock(side_effect=answers)
        with mock.patch.object(mt.time, "monotonic", lambda: now[0]), \
                mock.patch.object(mt.time, "sleep", lambda s: now.__setitem__(0, now[0] + s)):
            return mt.build(d)["wait_for"][2](dict(args, device="1", text="Play"))

    def test_a_screen_that_cant_be_read_yet_is_looked_at_again(self):
        found = [{"text": "Play now", "description": ""}]
        self.assertIn("on screen", str(self.wait([ToolError("no tree"), found])))

    def test_the_time_out_says_why(self):
        with self.assertRaisesRegex(ToolError, "timed out: no tree"):
            self.wait(ToolError("no tree"), timeout=3)


class AgentLinesTest(unittest.TestCase):
    def test_agent_lines_touch_android_only_from_the_user_s_socket(self):
        h = Harness(zoom="50")
        h.setup_globals()
        h.create_window()
        h.req(msg(V0, P.WP_VIEWPORT_SET_DESTINATION, "ii", 1280, 720), msg(LSUB, P.WL_SUBSURFACE_SET_POSITION, "ii", 0, 0))
        h.req(msg(S, P.WL_SURFACE_COMMIT))
        h.ev(msg(SEAT, 0, "u", 3))
        h.req(msg(SEAT, P.WL_SEAT_GET_TOUCH, "n", 40))
        proxy = wp.Proxy("", "", h.s.cfg)
        proxy.conns = [mock.Mock(session=h.s)]
        proxy.control_lines([b"agent down a 0.5 0.5"], user=False)
        self.assertEqual(h.s.fingers, {})
        proxy.control_lines([b"agent down a 0.5 0.5"], user=True)
        self.assertEqual(list(h.s.fingers), [("agent", "a")])
        h.s.macro_command(["record"])
        self.assertIsNotNone(h.s.mac_rec)
        proxy.control_lines([b"agent up a"], user=True)
        self.assertEqual(h.s.fingers, {})
        self.assertEqual(h.s.mac_rec["events"][-1][1][0], "up")         # a recording keeps the agent's touches


if __name__ == "__main__":
    unittest.main()
