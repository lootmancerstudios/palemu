# SPDX-License-Identifier: GPL-3.0-or-later
import os
import tempfile
import unittest

from waydroid_manager import lxcconfig
from waydroid_manager.instance import (Instance, mac_for_index, validate_id, validate_prop,
                                     validate_setting)
from waydroid_manager.netconfig import (HOSTS_BEGIN, HOSTS_END, NetConfig, describe_blockers, dhcp_hosts_text,
                                        etc_hosts_text, firewall_blockers, host_names, opening_rules)
from waydroid_manager.registry import allocate_index

# Shapes of the stock snippets (config_base + config_3 + config_4)
BASE_162 = """# Waydroid LXC Config

lxc.rootfs.path = /var/lib/waydroid/rootfs
lxc.arch = LXCARCH
lxc.autodev = 0
lxc.mount.auto = cgroup:ro sys:ro proc
lxc.console.path = none
lxc.include = /var/lib/waydroid/lxc/waydroid/config_nodes
lxc.include = /var/lib/waydroid/lxc/waydroid/config_session
lxc.hook.post-stop = /dev/null
"""
BASE_163 = BASE_162.replace("lxc.hook.post-stop = /dev/null", "lxc.hook.post-stop = LXCPOSTSTOP")
CONFIG_3 = """lxc.uts.name = waydroid
lxc.apparmor.profile = unconfined
lxc.seccomp.profile = /var/lib/waydroid/lxc/waydroid/waydroid.seccomp
lxc.no_new_privs = 1
lxc.init.cmd = /init
lxc.net.0.type = veth
lxc.net.0.flags = up
lxc.net.0.link = waydroid0
lxc.net.0.name = eth0
lxc.net.0.hwaddr = 00:16:3e:f9:d3:03
lxc.net.0.mtu = 1500
"""
CONFIG_4 = "lxc.pty.max = 10\nlxc.seccomp.allow_nesting = 1\n"


def build(base, **kw):
    args = dict(rootfs="/var/lib/waydroid-manager/instances/t1/rootfs",
                lxc_dir="/var/lib/waydroid-manager/lxc/wdm-t1", bridge="wdm0",
                mac="02:57:44:4d:00:01", veth="wdm1v", uts_name="waydroid-t1", arch="x86_64",
                kernel_release="7.0.0-38-generic",
                pidlimit_hook="/x/pidlimit.sh",
                apparmor_profile="lxc-waydroid", poststop_hook="/x/poststop.sh",
                netup_hook="/x/netup.sh", limits=["lxc.cgroup2.memory.high = 4G"])
    args.update(kw)
    return lxcconfig.build_config([base, CONFIG_3, CONFIG_4], **args)


def values(text, key):
    return [l.split("=", 1)[1].strip() for l in text.splitlines() if l.split("=", 1)[0].strip() == key]


class LxcConfigTest(unittest.TestCase):
    def check_common(self, text):
        self.assertEqual(values(text, "lxc.rootfs.path"), ["/var/lib/waydroid-manager/instances/t1/rootfs"])
        self.assertEqual(values(text, "lxc.include"), ["/var/lib/waydroid-manager/lxc/wdm-t1/config_nodes",
                                                       "/var/lib/waydroid-manager/lxc/wdm-t1/config_session"])
        self.assertEqual(values(text, "lxc.seccomp.profile"), ["/var/lib/waydroid-manager/lxc/wdm-t1/waydroid.seccomp"])
        self.assertEqual(values(text, "lxc.net.0.link"), ["wdm0"])
        self.assertEqual(values(text, "lxc.net.0.hwaddr"), ["02:57:44:4d:00:01"])
        self.assertEqual(values(text, "lxc.net.0.veth.pair"), ["wdm1v"])
        self.assertEqual(values(text, "lxc.net.0.script.up"), ["/x/netup.sh"])
        self.assertEqual(values(text, "lxc.uts.name"), ["waydroid-t1"])
        self.assertEqual(values(text, "lxc.arch"), ["x86_64"])
        self.assertEqual(values(text, "lxc.apparmor.profile"), ["lxc-waydroid"])
        self.assertEqual(values(text, "lxc.hook.post-stop"), ["/x/poststop.sh"])
        self.assertEqual(values(text, "lxc.no_new_privs"), ["0"])
        self.assertIn("lxc.cgroup2.memory.high = 4G", text)
        self.assertNotIn("/var/lib/waydroid/", text)
        self.assertNotIn("waydroid0", text)

    def test_stock_162(self):
        self.check_common(build(BASE_162))

    def test_stock_163_poststop_placeholder(self):
        self.check_common(build(BASE_163))

    def test_android_pids_fit_in_32_bit_bionic_mutexes(self):
        for release in ("6.14.0", "6.14.0-rc2", "7.0.0-38-generic"):
            with self.subTest(release=release):
                text = build(BASE_162 + "lxc.sysctl.kernel.pid_max = 4194304\n", kernel_release=release)
                self.assertEqual(values(text, "lxc.hook.start-host"), ["/x/pidlimit.sh"])
                self.assertEqual(values(text, "lxc.sysctl.kernel.pid_max"), [])

    def test_older_kernels_do_not_change_host_pid_limit(self):
        for release in ("5.15.0", "6.8.0-90-generic", "6.13.12", "unknown"):
            with self.subTest(release=release):
                text = build(BASE_162 + "lxc.sysctl.kernel.pid_max = 65535\n", kernel_release=release)
                self.assertEqual(values(text, "lxc.sysctl.kernel.pid_max"), [])
                self.assertEqual(values(text, "lxc.hook.start-host"), [])

    def test_apparmor_unloaded_falls_back_to_unconfined(self):
        self.assertEqual(values(build(BASE_162, apparmor_profile=None), "lxc.apparmor.profile"), ["unconfined"])

    def test_fail_closed_on_unknown_stock_path(self):
        with self.assertRaises(lxcconfig.ConfigError):
            build(BASE_162 + "lxc.mount.entry = /var/lib/waydroid/foo bar none bind 0 0\n")

    def test_fail_closed_on_placeholder(self):
        with self.assertRaises(lxcconfig.ConfigError):
            build(BASE_162 + "lxc.hook.start = LXCSTARTHOOK\n")

    def test_cgroup_limits(self):
        self.assertEqual(lxcconfig.cgroup_limits("2", "0-3", "4G"),
                         ["lxc.cgroup2.cpu.max = 200000 100000", "lxc.cgroup2.cpuset.cpus = 0-3",
                          "lxc.cgroup2.memory.high = 4G"])
        self.assertEqual(lxcconfig.cgroup_limits("1.5"), ["lxc.cgroup2.cpu.max = 150000 100000"])
        self.assertEqual(lxcconfig.cgroup_limits(), [])

    def test_pick_cpus(self):
        host = list(range(8))
        self.assertEqual(lxcconfig.parse_cpus("0-2,5\n"), [0, 1, 2, 5])
        self.assertEqual(lxcconfig.pick_cpus("2", host), "1,2")  # CPU 0 (interrupts) last
        self.assertEqual(lxcconfig.pick_cpus("1.5", host, [("2", [1, 2]), ("2", [3, 4])]), "5,6")
        # instances 1 and 3 running after 2 was deleted: no shared CPUs while others are idle
        self.assertEqual(lxcconfig.pick_cpus("2", host, [("2", [1, 2]), ("2", [5, 6])]), "3,4")
        full = [("2", [0, 1]), ("2", [2, 3]), ("2", [4, 5]), ("2", [6, 7]), ("2", [0, 1])]
        self.assertEqual(lxcconfig.pick_cpus("2", host, full), "2,3")  # host full: least shared
        # a wide pin or no pin spreads its limit: 2 over 0-5, 4 over all
        self.assertEqual(lxcconfig.pick_cpus("2", host, [("2", range(6)), ("2", [6, 7])]), "1,2")
        self.assertEqual(lxcconfig.pick_cpus("2", host, [("4", []), ("2", [1, 2])]), "3,4")
        self.assertEqual(lxcconfig.pick_cpus("8", host), "")
        self.assertEqual(lxcconfig.pick_cpus("2", []), "")  # no cpuset controller

    def test_pick_cpus_one_thread_per_core(self):
        host = list(range(8))
        intel = {c: [c & ~1, c | 1] for c in host}  # SMT siblings 0/1, 2/3, ...
        self.assertEqual(lxcconfig.pick_cpus("2", host, cores=intel), "2,4")
        amd = {c: [c % 4, c % 4 + 4] for c in host}  # SMT siblings 0/4, 1/5, ...
        self.assertEqual(lxcconfig.pick_cpus("2", host, cores=amd), "1,2")
        # idle cores first, even CPU 0's, before a busy core's free thread
        self.assertEqual(lxcconfig.pick_cpus("2", host, [("2", [1, 2])], amd), "0,3")
        self.assertEqual(lxcconfig.pick_cpus("4", host, [("4", [0, 1, 2, 3])], amd), "4,5,6,7")

    def test_config_cpuset_reads_cgroup_limits(self):
        self.assertEqual(lxcconfig.config_cpuset(lxcconfig.cgroup_limits("2", "3,5-6", "4G")), [3, 5, 6])
        self.assertEqual(lxcconfig.config_cpuset(["lxc.cgroup2.cpuset.cpus=1\n"]), [1])
        self.assertEqual(lxcconfig.config_cpuset(lxcconfig.cgroup_limits("2")), [])

    def test_session_entries(self):
        text = lxcconfig.session_entries("/run/waydroid-manager/instances/t1/wayland-0", "",
                                         "/var/lib/waydroid-manager/instances/t1/data")
        self.assertIn("lxc.mount.entry = /run/waydroid-manager/instances/t1/wayland-0 run/xdg/wayland-0 none rbind,create=file 0 0", text)
        self.assertIn("lxc.mount.entry = /var/lib/waydroid-manager/instances/t1/data data none rbind 0 0", text)
        self.assertNotIn("pulse", text)
        self.assertNotIn("venus", text)
        text = lxcconfig.session_entries("/w", "", "/d", "/run/waydroid-manager/instances/t1/venus")
        self.assertIn("/run/waydroid-manager/instances/t1/venus dev/venus none rbind,ro,create=dir 0 0", text)
        with self.assertRaises(lxcconfig.ConfigError):
            lxcconfig.session_entries("/run/a b", "", "/data")


class InstanceTest(unittest.TestCase):
    def test_ids_are_numbers(self):
        for ok in ("0", "1", "2", "99", "240"):
            self.assertEqual(validate_id(ok), ok)
        self.assertEqual(validate_id(0), "0")
        for bad in ("", "00", "default", "241", "01", "t1", "-1", "1a", "../x", "game_2"):
            with self.assertRaises(ValueError):
                validate_id(bad)

    def test_settings_validation(self):
        self.assertEqual(validate_setting("memory", "4gb"), "4G")
        self.assertEqual(validate_setting("cpus", "2.0"), "2")
        self.assertEqual(validate_setting("cpuset", "ALL"), "all")
        self.assertEqual(validate_setting("root", "off"), "false")
        self.assertEqual(validate_setting("close_action", "FREEZE"), "freeze")
        self.assertEqual(validate_setting("zoom", "75%"), "75")
        self.assertEqual(validate_setting("zoom", "AUTO"), "auto")
        self.assertEqual(validate_setting("device_model", "pixel_7"), "pixel_7")
        self.assertEqual(validate_setting("width", "0"), "0")      # match the display
        for k, v in (("width", "-1"), ("cpuset", "0-3;rm"), ("memory", "lots"), ("close_action", "explode"),
                     ("name", "a\nb"), ("bogus", "1"), ("cpus", ""), ("memory", ""), ("memory", "100M"),
                     ("zoom", "10"), ("device_model", "nokia3310")):
            with self.assertRaises(ValueError):
                validate_setting(k, v)

    def test_resource_defaults_follow_host_memory(self):
        from unittest import mock
        from waydroid_manager import instance
        with mock.patch.object(instance, "host_memory_bytes", return_value=30 * 1024 ** 3):
            self.assertEqual(instance.default_memory(), "4G")
        with mock.patch.object(instance, "host_memory_bytes", return_value=4 * 1024 ** 3):
            self.assertEqual(instance.default_memory(), "2G")
        with mock.patch.object(instance.os, "cpu_count", return_value=1):
            self.assertEqual(instance.default_cpus(), "1")

    def test_unset_settings_read_as_defaults(self):
        inst = Instance.new("5", 5, 1000, "1-1", {}, {})
        from waydroid_manager.instance import default_cpus, default_memory
        self.assertEqual(inst.get("memory"), default_memory())
        self.assertEqual(inst.get("cpus"), default_cpus())
        self.assertEqual(inst.get("name"), "Instance 5")

    def test_props(self):
        self.assertEqual(validate_prop("ro.hardware.egl", "mesa"), "mesa")
        for k, v in (("bad key", "x"), ("ro.x", "a\nb"), ("ro.x", "%(y)s")):
            with self.assertRaises(ValueError):
                validate_prop(k, v)

    def test_root_only_props(self):
        for k in ("ro.debuggable", "ro.secure", "ro.adb.secure", "service.adb.root", "ro.boot.mode",
                  "persist.sys.root_access", "ctl.start"):
            with self.assertRaises(ValueError):
                validate_prop(k, "1")
            self.assertEqual(validate_prop(k, "1", trusted=True), "1")
        for k in ("ro.product.model", "ro.build.tags", "persist.waydroid.multi_windows", "ro.debuggable.x"):
            self.assertEqual(validate_prop(k, "1"), "1")

    def test_percent_in_saved_values_is_literal(self):
        inst = Instance.new("4", 4, 1000, "1-1", {}, {})
        inst.cfg["instance"]["name"] = "100%(x)s"
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "instance.cfg")
            with open(p, "w") as f:
                inst.cfg.write(f)
            self.assertEqual(Instance.load("4", path=p).name, "100%(x)s")

    def test_open_in_container_refuses_symlinks(self):
        from waydroid_manager.daemon.util import open_in_container
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "real", "input"))
            open(os.path.join(d, "real", "input", "f"), "w").close()
            os.symlink(os.path.join(d, "real"), os.path.join(d, "dev"))
            rel = d.lstrip("/")
            os.close(open_in_container(os.getpid(), rel + "/real/input/f", os.O_RDONLY))
            for target in ("/dev/input/f", "/real/input/link"):
                if target.endswith("link"):
                    os.symlink(os.path.join(d, "real", "input", "f"), os.path.join(d, "real", "input", "link"))
                with self.assertRaises(OSError):
                    open_in_container(os.getpid(), rel + target, os.O_RDONLY)

    def test_new_instance_layout_and_roundtrip(self):
        inst = Instance.new("3", 3, 1000, "100-200", {"arch": "x86_64", "vendor_type": "MAINLINE"}, {"a.b": "1"})
        self.assertEqual(inst.binder("binder"), "binderfs/wdm3-binder")
        self.assertEqual(inst.binder("hwbinder"), "binderfs/wdm3-hwbinder")
        self.assertEqual(inst.mac, mac_for_index(3))
        self.assertEqual(inst.veth, "wdm3v")
        self.assertEqual(inst.get("close_action"), "stop")
        self.assertEqual(inst.get("name"), "Instance 3")
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "instance.cfg")
            inst.set("width", "1280")
            inst.save(p)
            again = Instance.load("3", p)
            self.assertEqual(again.get("width"), "1280")
            self.assertEqual(again.index, 3)
            self.assertEqual(again.cfg["properties"]["a.b"], "1")
            self.assertEqual(oct(os.stat(p).st_mode & 0o777), "0o644")

    def test_macs_unique_and_never_bridge(self):
        macs = {mac_for_index(i) for i in range(0, 241)}
        self.assertEqual(len(macs), 241)
        self.assertNotIn("02:57:44:4d:00:00", macs)  # the bridge's own MAC


class AdbNamesTest(unittest.TestCase):
    def test_adb_key(self):
        from waydroid_manager.instance import validate_adb_key
        key = "QAAAA" + "b3BlbnNzaC1yc2E" * 30 + "= felipe@host"
        self.assertEqual(validate_adb_key(key + "\n"), key)
        for bad in ("short= x@y", key + "\nsecond line", key.replace("@", "@$(reboot)"), key + "; rm"):
            with self.assertRaises(ValueError):
                validate_adb_key(bad)

    def test_host_names(self):
        self.assertEqual(host_names([("2", "root dev"), ("0", "Stock Waydroid"), ("1", "Root-Dev!"), ("3", "日本")]),
                         {"0": "waydroid-stock-waydroid", "1": "waydroid-root-dev", "2": "waydroid-root-dev-2",
                          "3": "waydroid-3"})
        # the "-<id>" fallback can itself be taken
        names = host_names([("1", "a"), ("2", "a-3"), ("3", "a")])
        self.assertEqual(len(set(names.values())), 3)

    def test_etc_hosts_block_replaced_then_removed(self):
        base = "127.0.0.1 localhost\n::1 ip6-localhost\n"
        one = etc_hosts_text(base, [("10.0.0.11", "waydroid-a")])
        self.assertTrue(one.startswith(base))
        two = etc_hosts_text(one, [("10.0.0.12", "waydroid-b")])
        self.assertEqual(two.count(HOSTS_BEGIN), 1)
        self.assertNotIn("waydroid-a", two)
        self.assertIn("10.0.0.12 waydroid-b\n", two)
        self.assertEqual(etc_hosts_text(two, []), base)

    def test_etc_hosts_untouched_without_block(self):
        for text in ("", "127.0.0.1 localhost\n\n\n", "127.0.0.1 localhost"):
            self.assertEqual(etc_hosts_text(text, []), text)

    def test_etc_hosts_missing_end_keeps_user_lines(self):
        base = "127.0.0.1 localhost\n"
        broken = etc_hosts_text(base, [("10.0.0.11", "waydroid-a")]).replace(HOSTS_END + "\n", "") + "1.2.3.4 mine\n"
        fixed = etc_hosts_text(broken, [("10.0.0.12", "waydroid-b")])
        self.assertEqual(fixed.count(HOSTS_BEGIN), 1)
        self.assertNotIn("waydroid-a", fixed)
        self.assertIn("1.2.3.4 mine\n", fixed)
        self.assertEqual(etc_hosts_text(fixed, []), base + "1.2.3.4 mine\n")


class NetConfigTest(unittest.TestCase):
    def test_addresses(self):
        n = NetConfig("wdm0", "192.168.241.0/24")
        self.assertEqual(str(n.gateway), "192.168.241.1")
        self.assertEqual(str(n.ip_for_index(0)), "192.168.241.10")
        self.assertEqual(str(n.ip_for_index(1)), "192.168.241.11")
        self.assertEqual(str(n.ip_for_index(240)), "192.168.241.250")
        env = n.env()
        self.assertEqual(env["WDM_BRIDGE"], "wdm0")
        self.assertEqual(env["WDM_NFT_TABLE"], "waydroid_manager")
        self.assertEqual(env["WDM_DHCP_START"], "192.168.241.0")

    def test_rejects_bad_config(self):
        for args in (("averyveryverylongbridge", "192.168.241.0/24"), ("br", "192.168.241.0/28"),
                     ("br", "192.168.241.5/24")):
            with self.assertRaises(ValueError):
                NetConfig(*args)

    def test_overlap_detection(self):
        n = NetConfig("wdm0", "192.168.241.0/24")
        routes = [{"dst": "default", "dev": "eth0"}, {"dst": "192.168.240.0/24", "dev": "waydroid0"},
                  {"dst": "192.168.241.0/24", "dev": "wdm0"}, {"dst": "192.168.0.0/16", "dev": "tun0"}]
        self.assertEqual(n.overlapping_routes(routes), ["192.168.0.0/16 dev tun0"])

    def test_vpn_catch_all_routes_are_not_conflicts(self):
        n = NetConfig("wdm0", "192.168.241.0/24")
        routes = [{"dst": "0.0.0.0/1", "dev": "tun0"}, {"dst": "128.0.0.0/1", "dev": "tun0"}]
        self.assertEqual(n.overlapping_routes(routes), [])

    def test_auto_subnet_moves_off_a_taken_one(self):
        from waydroid_manager.netconfig import AUTO_SUBNETS
        n = NetConfig("wdm0", AUTO_SUBNETS[0], auto=True)
        taken = [{"dst": "192.168.0.0/16", "dev": "eth0"}, {"dst": "172.16.0.0/12", "dev": "tun0"}]
        self.assertEqual(n.free_subnet(taken), "10.241.241.0/24")
        self.assertEqual(n.free_subnet([]), AUTO_SUBNETS[0])        # stays where it is when free
        remap = n.move_to("10.241.241.0/24")
        self.assertEqual(remap("192.168.241.11"), "10.241.241.11")
        self.assertEqual(str(n.ip_for_index(1)), "10.241.241.11")
        self.assertEqual(n.env()["WDM_ADDR"], "10.241.241.1")
        everything = [{"dst": "10.0.0.0/8", "dev": "a"}, {"dst": "172.16.0.0/12", "dev": "b"},
                      {"dst": "192.168.0.0/16", "dev": "c"}]
        self.assertIsNone(n.free_subnet(everything))

    def test_auto_subnet_config(self):
        import os
        import tempfile
        from unittest import mock
        from waydroid_manager import paths
        with tempfile.TemporaryDirectory() as d:
            conf = os.path.join(d, "daemon.conf")
            state = os.path.join(d, "subnet")
            with mock.patch.object(paths, "AUTO_SUBNET_FILE", state):
                for value, auto in (("auto", True), ("192.168.241.0/24", True), ("10.55.0.0/24", False)):
                    with open(conf, "w") as f:
                        f.write("[network]\nsubnet = {}\n".format(value))
                    self.assertEqual(NetConfig.load(conf).auto, auto, value)
                with open(state, "w") as f:
                    f.write("172.29.241.0/24\n")
                with open(conf, "w") as f:
                    f.write("[network]\nsubnet = auto\nisolate_instances = false\n")
                n = NetConfig.load(conf)
                self.assertEqual(str(n.network), "172.29.241.0/24")      # the one chosen before
                self.assertEqual(n.env()["WDM_ISOLATE"], "false")

    def test_hosts_file(self):
        self.assertEqual(dhcp_hosts_text([("02:..:02", "10.0.0.12"), ("02:..:01", "10.0.0.11")]),
                         "02:..:01,10.0.0.11\n02:..:02,10.0.0.12\n")


def _chain(family, table, name, hook, policy):
    return {"chain": {"family": family, "table": table, "name": name, "handle": 1, "type": "filter",
                      "hook": hook, "prio": 0, "policy": policy}}


# `nft -j list ruleset` (nft 1.1.7) on Artix with Docker's FORWARD DROP in iptables-nft, Arch's
# default /etc/nftables.conf, our own table, a firewalld table, an IPv6-only table, and one rule we added
RULESET = {"nftables": [
    {"metainfo": {"version": "1.1.7", "release_name": "Commodore Bullmoose #8", "json_schema_version": 1}},
    {"table": {"family": "ip", "name": "filter", "handle": 1}},
    _chain("ip", "filter", "FORWARD", "forward", "drop"),
    _chain("ip", "filter", "INPUT", "input", "accept"),
    {"chain": {"family": "ip", "table": "nat", "name": "POSTROUTING", "handle": 1, "type": "nat",
               "hook": "postrouting", "prio": 100, "policy": "accept"}},
    {"table": {"family": "inet", "name": "filter", "handle": 8}},
    _chain("inet", "filter", "input", "input", "drop"),
    _chain("inet", "filter", "forward", "forward", "drop"),
    {"chain": {"family": "inet", "table": "filter", "name": "helper", "handle": 3}},    # not a base chain
    _chain("inet", "waydroid_manager", "forward", "forward", "drop"),
    _chain("inet", "firewalld", "filter_FORWARD", "forward", "accept"),
    _chain("ip6", "filter6", "forward6", "forward", "drop"),
    {"rule": {"family": "inet", "table": "filter", "chain": "input", "handle": 9, "comment": "allow sshd",
              "expr": [{"match": {"op": "==", "left": {"payload": {"protocol": "tcp", "field": "dport"}},
                                  "right": 22}}, {"accept": None}]}},
    {"rule": {"family": "inet", "table": "filter", "chain": "forward", "handle": 12, "comment": "waydroid-manager",
              "expr": [{"match": {"op": "==", "left": {"meta": {"key": "iifname"}}, "right": "wdm0"}},
                       {"accept": None}]}},
]}


class HostFirewallTest(unittest.TestCase):
    ARCH = [("inet", "filter", "input", "input"), ("inet", "filter", "forward", "forward")]

    def test_drop_policies_of_other_tables_block(self):
        # our iptables-nft rules come first in ip filter, so Docker's FORWARD DROP there is no blocker
        self.assertEqual(firewall_blockers(RULESET, "iptables-nft"), self.ARCH)

    def test_ip_filter_blocks_when_our_rules_are_elsewhere(self):
        for backend in ("nft", "iptables-legacy", ""):
            with self.subTest(backend=backend):
                self.assertEqual(firewall_blockers(RULESET, backend),
                                 [("ip", "filter", "FORWARD", "forward")] + self.ARCH)

    def test_no_nftables_rules(self):
        self.assertEqual(firewall_blockers({}, "iptables-nft"), [])
        self.assertEqual(firewall_blockers({"nftables": [{"metainfo": {}}]}, "nft"), [])

    def test_opening_rules(self):
        tag = ["comment", '"waydroid-manager"']
        self.assertEqual(opening_rules(self.ARCH, "wdm0"), [
            ["nft", "insert", "rule", "inet", "filter", "input", "iifname", '"wdm0"', "udp", "dport", "{ 53, 67 }",
             "accept"] + tag,
            ["nft", "insert", "rule", "inet", "filter", "input", "iifname", '"wdm0"', "tcp", "dport", "{ 53, 67 }",
             "accept"] + tag,
            ["nft", "insert", "rule", "inet", "filter", "forward", "iifname", '"wdm0"', "accept"] + tag,
            ["nft", "insert", "rule", "inet", "filter", "forward", "oifname", '"wdm0"', "accept"] + tag,
        ])

    def test_description(self):
        self.assertEqual(describe_blockers(self.ARCH), "table inet filter (input, forward)")
        self.assertEqual(describe_blockers([("ip", "filter", "FORWARD", "forward")] + self.ARCH),
                         "table ip filter (FORWARD)\ntable inet filter (input, forward)")


class RegistryTest(unittest.TestCase):
    def test_lowest_free_number_is_reused(self):
        self.assertEqual(allocate_index([]), 1)
        self.assertEqual(allocate_index([1, 2, 3]), 4)
        self.assertEqual(allocate_index([2, 3, 14]), 1)       # #1 was deleted: reuse it
        self.assertEqual(allocate_index([1, 2, 3, 14]), 4)

    def test_limit(self):
        with self.assertRaises(RuntimeError):
            allocate_index(range(1, 241))


class DevicesTest(unittest.TestCase):
    def test_preset_props(self):
        from waydroid_manager import devices
        p = devices.props_for("galaxy_s24_ultra")
        self.assertEqual(p["ro.product.waydroid.model"], "SM-S928B")
        self.assertEqual(p["ro.build.product"], "e3q")
        self.assertEqual(p["ro.product.board"], "e3q")
        self.assertEqual(p["ro.hardware"], "e3q")
        self.assertEqual(p["ro.bootloader"], "e3q")
        self.assertEqual(p["ro.build.tags"], "release-keys")
        self.assertTrue({"ro.product.waydroid." + f for f in devices.FIELDS}.issubset(p))
        default = devices.props_for("waydroid")
        self.assertEqual(default["ro.product.waydroid.model"], "Pixel 8 Pro")
        self.assertEqual(default["ro.build.product"], "husky")
        custom = devices.props_for("custom", {"ro.product.waydroid.model": "X1", "ro.product.waydroid.brand": "",
                                              "other": "y"})
        self.assertEqual(custom, {"ro.product.waydroid.model": "X1", "ro.build.tags": "release-keys"})

    def test_build_props_report_a_production_build(self):
        from waydroid_manager import devices
        image = {"ro.build.version.release": "13", "ro.build.id": "TQ3A.230901.001",
                 "ro.build.version.incremental": "eng.aleast.20260927.143833", "ro.lineage.device": "waydroid_x86_64",
                 "ro.lineage.version": "20.0-20260927-GAPPS-waydroid_x86_64", "ro.modversion": "20.0-GAPPS"}
        p = devices.build_props(devices.props_for("pixel_8_pro"), image)
        num = p["ro.build.version.incremental"]
        self.assertTrue(num.isdigit() and len(num) == 8)
        fp = "google/husky/husky:13/TQ3A.230901.001/{}:user/release-keys".format(num)
        self.assertEqual(p["ro.build.fingerprint"], fp)
        self.assertEqual(p["ro.build.description"], "husky-user 13 TQ3A.230901.001 {} release-keys".format(num))
        self.assertEqual(p["ro.build.display.id"], "TQ3A.230901.001")
        # a "user" ro.build.type at boot makes system_server enforce the VINTF check that a host kernel
        # without SELinux fails ("internal problem with your device"): it stays the image's, patched after boot
        self.assertNotIn("ro.build.type", p)
        self.assertEqual(p["ro.lineage.version"], "20.0-20260927-GAPPS-husky")
        self.assertNotIn("ro.modversion", p)        # nothing of Waydroid's in it: left alone
        for part in devices.PARTITIONS:
            self.assertEqual(p["ro.{}.build.fingerprint".format(part)], fp)
            self.assertEqual((p["ro.{}.build.type".format(part)], p["ro.{}.build.tags".format(part)]),
                             ("user", "release-keys"))
        joined = " ".join(p.values())
        for tell in ("userdebug", "test-keys", "eng.", "aleasto", "x86", "waydroid", "lineage_"):
            self.assertNotIn(tell, joined)
        # a custom device without a name or brand still stops being a debug build, but gets no fingerprint
        custom = devices.build_props(devices.props_for("custom", {"ro.product.waydroid.device": "x1"}), image)
        self.assertEqual(custom["ro.system.build.type"], "user")
        self.assertNotIn("ro.build.fingerprint", custom)


if __name__ == "__main__":
    unittest.main()
