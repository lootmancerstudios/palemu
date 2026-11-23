# SPDX-License-Identifier: GPL-3.0-or-later
"""Network parameters for the shared palemu bridge."""
import configparser
import ipaddress
import json
import re
import subprocess
from typing import Optional

from . import paths
from .instance import MAX_INDEX

DEFAULTS = {
    "bridge": "plm0",
    "subnet": "auto",
    "use_nft": "false",
    "isolate_instances": "true",
}


# subnet = auto: the first of these that no network of the host's uses, kept once chosen so
# instances keep their addresses. Three private ranges, so one of them is free on nearly any LAN or VPN.
AUTO_SUBNETS = ("192.168.241.0/24", "172.29.241.0/24", "10.241.241.0/24",
                "192.168.249.0/24", "172.29.249.0/24", "10.249.241.0/24")
LEGACY_DEFAULT = AUTO_SUBNETS[0]   # what daemon.conf used to set; treated as auto
# A route this broad is a VPN's catch-all (0.0.0.0/1 and 128.0.0.0/1), not a network: our more
# specific route on the bridge wins over it
CATCH_ALL_PREFIX = 8


def read_auto_subnet() -> Optional[str]:
    """The subnet an automatic network last moved to, if it is still one of ours."""
    try:
        with open(paths.AUTO_SUBNET_FILE) as f:
            subnet = f.read().strip()
        return subnet if subnet in AUTO_SUBNETS else None
    except OSError:
        return None


def write_auto_subnet(subnet: str) -> None:
    import os
    os.makedirs(paths.STATE_DIR, exist_ok=True)
    tmp = paths.AUTO_SUBNET_FILE + ".tmp"
    with open(tmp, "w") as f:
        f.write(subnet + "\n")
    os.replace(tmp, paths.AUTO_SUBNET_FILE)


class NetConfig:
    def __init__(self, bridge: str, subnet: str, use_nft: bool = False, isolate: bool = True, auto: bool = False):
        if len(bridge) > 15:
            raise ValueError("bridge name must be at most 15 characters")
        self.bridge = bridge
        self.network = ipaddress.ip_network(subnet, strict=True)
        if self.network.version != 4:
            raise ValueError("only IPv4 subnets are supported")
        if self.network.num_addresses < MAX_INDEX + 16:
            raise ValueError("subnet {} is too small; use a /24 or larger".format(subnet))
        self.use_nft = use_nft
        self.isolate = isolate
        self.auto = auto

    @classmethod
    def load(cls, path: Optional[str] = None) -> "NetConfig":
        """The network's settings from the [network] section of /etc/palemu/daemon.conf, an automatic
        subnet resolved."""
        cfg = configparser.ConfigParser(interpolation=None)
        cfg.read(path or paths.CONFIG_FILE)
        sec = cfg["network"] if "network" in cfg else {}
        get = lambda k: sec.get(k, DEFAULTS[k])  # noqa: E731
        subnet = get("subnet").strip()
        auto = subnet.lower() in ("auto", "") or subnet == LEGACY_DEFAULT
        if auto:
            subnet = read_auto_subnet() or AUTO_SUBNETS[0]
        return cls(get("bridge"), subnet,
                   get("use_nft").lower() == "true",
                   get("isolate_instances").lower() == "true", auto)

    @property
    def gateway(self):
        return self.network.network_address + 1

    def ip_for_index(self, index: int):
        """A device's fixed address: .10 + its number (#0 at .10)."""
        if not 0 <= index <= MAX_INDEX:
            raise ValueError("index out of range")
        return self.network.network_address + 10 + index

    def env(self) -> dict:
        """Environment for data/palemu-net.sh."""
        return {
            "PLM_BRIDGE": self.bridge,
            "PLM_ADDR": str(self.gateway),
            "PLM_NETMASK": str(self.network.netmask),
            "PLM_NETWORK": str(self.network),
            "PLM_DHCP_START": str(self.network.network_address),
            "PLM_VARRUN": paths.RUN_DIR,
            "PLM_HOSTSFILE": paths.DHCP_HOSTS_FILE,
            "PLM_LEASEFILE": "/var/lib/misc/dnsmasq.{}.leases".format(self.bridge),
            "PLM_USE_NFT": "true" if self.use_nft else "false",
            "PLM_NFT_TABLE": "palemu",
            "PLM_ISOLATE": "true" if self.isolate else "false",
        }

    def env_file_text(self) -> str:
        return "".join("{}={}\n".format(k, v) for k, v in sorted(self.env().items()))

    def overlapping_routes(self, routes: list = None, network=None) -> list:
        """Routes (other than our own bridge) that overlap the subnet (or network)."""
        network = network or self.network
        if routes is None:
            routes = host_routes()
        bad = []
        for r in routes:
            dst = r.get("dst", "")
            if not dst or dst == "default" or r.get("dev") == self.bridge or r.get("type") in ("local", "broadcast"):
                continue
            try:
                net = ipaddress.ip_network(dst if "/" in dst else dst + "/32", strict=False)
            except ValueError:
                continue
            if net.prefixlen >= CATCH_ALL_PREFIX and net.overlaps(network):
                bad.append("{} dev {}".format(dst, r.get("dev", "?")))
        return bad

    def free_subnet(self, routes: list = None) -> Optional[str]:
        """The first automatic subnet no route of the host's overlaps (ours first); None if all are taken."""
        if routes is None:
            routes = host_routes()
        for cand in (str(self.network),) + AUTO_SUBNETS:
            if not self.overlapping_routes(routes, ipaddress.ip_network(cand)):
                return cand
        return None

    def move_to(self, subnet: str):
        """Switch subnet; returns a function mapping an address of the old subnet to the new one."""
        old = self.network
        self.network = ipaddress.ip_network(subnet, strict=True)
        new = self.network
        return lambda ip: str(new.network_address + (int(ipaddress.ip_address(ip)) - int(old.network_address)))


def host_routes() -> list:
    """The host's IPv4 routes, all tables, as `ip -j` gives them; [] if it can't tell."""
    try:
        out = subprocess.run(["ip", "-j", "-4", "route", "show", "table", "all"],
                             capture_output=True, text=True, check=True).stdout
        return json.loads(out or "[]")
    except (OSError, subprocess.CalledProcessError, ValueError):
        return []


def dhcp_hosts_text(entries: list) -> str:
    """entries: iterable of (mac, ip) -> dnsmasq --dhcp-hostsfile content."""
    return "".join("{},{}\n".format(mac, ip) for mac, ip in sorted(entries))


HOSTS_BEGIN = "# BEGIN palemu (instance names for adb; managed, do not edit)"
HOSTS_END = "# END palemu"
HOSTS_ENTRY_RE = re.compile(r"^[0-9a-fA-F.:]+ palemu-[a-z0-9-]+$")   # also what uninstall.sh's sed removes


def host_names(instances: list) -> dict:
    """[(id, display name)] -> {id: "palemu-<name>"}, unique (a clash gets "-<id>")."""
    names, used = {}, set()
    for iid, name in sorted(instances, key=lambda i: int(i[0])):
        slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40].strip("-")
        host = "palemu-" + (slug or iid)
        while host in used:
            host += "-" + iid
        used.add(host)
        names[iid] = host
    return names


def etc_hosts_text(text: str, entries: list) -> str:
    """/etc/hosts with our block replaced by entries [(ip, host)] (removed when there are none).
    Lines outside the block are kept as they are."""
    lines = text.splitlines()
    if HOSTS_BEGIN not in lines and not entries:
        return text
    while HOSTS_BEGIN in lines:
        start = end = lines.index(HOSTS_BEGIN)
        if HOSTS_END in lines[start:]:
            end = lines.index(HOSTS_END, start)
        else:   # END was deleted: take only our entries, never the user's lines after them
            while end + 1 < len(lines) and HOSTS_ENTRY_RE.match(lines[end + 1]):
                end += 1
        if start and not lines[start - 1].strip():
            start -= 1   # the blank line we put before the block
        del lines[start:end + 1]
    if entries:
        if lines and lines[-1].strip():
            lines.append("")
        lines += [HOSTS_BEGIN] + ["{} {}".format(ip, host) for ip, host in sorted(entries)] + [HOSTS_END]
    return "\n".join(lines) + "\n" if lines else ""


# Opening the host's own firewall: Arch's default nftables.conf drops forwarded and incoming traffic
# by policy, and an accept in our rules (another table or backend) can't override a drop elsewhere.
NFT_TABLE = "palemu"           # net.sh's PLM_NFT_TABLE
OUR_RULE_COMMENT = "palemu"    # tags the rules opening_rules adds to the host's tables


def firewall_blockers(ruleset, backend: str) -> list:
    """The host's nftables base chains that drop what our rules accept: [(family, table, chain, hook)]
    on the input or forward hook with policy drop. ruleset: `nft -j list ruleset` output; backend:
    what net.sh wrote to network_up. With "iptables-nft" our rules come first in iptables' own ip
    filter table, so its policy (Docker's FORWARD DROP) doesn't matter."""
    out = []
    for item in ruleset.get("nftables", []):
        c = item.get("chain")
        if (not c or c.get("hook") not in ("input", "forward") or c.get("policy") != "drop"
                or c.get("family") not in ("ip", "inet") or c.get("table") == NFT_TABLE):
            continue
        if backend == "iptables-nft" and (c["family"], c["table"]) == ("ip", "filter"):
            continue
        out.append((c["family"], c["table"], c["name"], c["hook"]))
    return out


def opening_rules(blockers: list, bridge: str) -> list:
    """nft commands letting the bridge through the blocking chains: forwarding both ways, and DHCP
    and DNS to the host. Each rule carries OUR_RULE_COMMENT, for net.sh's close-firewall."""
    tag = ["comment", '"{}"'.format(OUR_RULE_COMMENT)]
    dev = '"{}"'.format(bridge)
    cmds = []
    for family, table, chain, hook in blockers:
        if hook == "forward":
            matches = [["iifname", dev], ["oifname", dev]]
        else:
            matches = [["iifname", dev, proto, "dport", "{ 53, 67 }"] for proto in ("udp", "tcp")]
        cmds += [["nft", "insert", "rule", family, table, chain] + m + ["accept"] + tag for m in matches]
    return cmds


def describe_blockers(blockers: list) -> str:
    """For the user: "table inet filter (input, forward)", one table per line."""
    tables = {}
    for family, table, chain, _hook in blockers:
        tables.setdefault((family, table), []).append(chain)
    return "\n".join("table {} {} ({})".format(f, t, ", ".join(c)) for (f, t), c in tables.items())
