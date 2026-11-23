# SPDX-License-Identifier: GPL-3.0-or-later
"""The shared palemu bridge + dnsmasq.

Bridge setup and dnsmasq always (re)start together: recreating the bridge
under a running dnsmasq breaks its DHCP socket. dnsmasq runs as a transient
systemd unit (without systemd: daemonized, found by its pidfile) so restarting
the daemon does not take networking down.
"""
import json
import os
import shutil
import signal
import threading
import time
from typing import Callable, Optional

from .. import paths
from ..netconfig import (NetConfig, dhcp_hosts_text, etc_hosts_text, firewall_blockers, opening_rules,
                         write_auto_subnet)
from .util import log, run

DNSMASQ_UNIT = "palemu-dnsmasq.service"


def dnsmasq_pid() -> Optional[int]:
    """Our dnsmasq without systemd (net.sh's pidfile; it may be stale)."""
    try:
        with open(os.path.join(paths.RUN_DIR, "dnsmasq.pid")) as f:
            pid = int(f.read().strip())
        with open("/proc/{}/comm".format(pid)) as f:
            return pid if f.read().strip() == "dnsmasq" else None
    except (OSError, ValueError):
        return None


def signal_dnsmasq(sig: int) -> bool:
    """False when none runs (it may exit at any moment)."""
    pid = dnsmasq_pid()
    try:
        if pid:
            os.kill(pid, sig)
            return True
    except ProcessLookupError:
        pass
    return False


def firewall_consent() -> str:
    """The admin's answer to opening the host's own firewall for devices: allow, deny or ask."""
    try:
        with open(paths.FIREWALL_CONSENT_FILE) as f:
            answer = f.read().strip()
    except OSError:
        return "ask"
    return answer if answer in ("allow", "deny") else "ask"


def set_firewall_consent(answer: str) -> None:
    os.makedirs(paths.STATE_DIR, exist_ok=True)
    tmp = paths.FIREWALL_CONSENT_FILE + ".tmp"
    with open(tmp, "w") as f:
        f.write(answer + "\n")
    os.replace(tmp, paths.FIREWALL_CONSENT_FILE)


def nft_ruleset() -> Optional[dict]:
    """`nft -j list ruleset` as JSON; None without nft."""
    if not shutil.which("nft"):
        return None
    r = run(["nft", "-j", "list", "ruleset"], check=False)
    try:
        return json.loads(r.stdout) if r.returncode == 0 else None
    except ValueError:
        return None


class Network:
    def __init__(self, cfg: Optional[NetConfig] = None):
        self.cfg = cfg or NetConfig.load()
        self.lock = threading.Lock()
        self.blockers = []      # the host's firewall chains that cut devices off, as of the last start
        self.on_move = None     # called after an automatic subnet moved: the /etc/hosts names follow

    def _env(self) -> dict:
        """What net.sh is told of the network, in its environment."""
        return self.cfg.env()

    def is_up(self) -> bool:
        return (os.path.exists(os.path.join(paths.RUN_DIR, "network_up"))
                and os.path.isdir("/sys/class/net/" + self.cfg.bridge)
                and self._dnsmasq_running())

    def _dnsmasq_running(self) -> bool:
        if paths.systemd_booted():
            return run(["systemctl", "is-active", "-q", DNSMASQ_UNIT], check=False).returncode == 0
        return dnsmasq_pid() is not None

    def _dnsmasq_reload(self) -> None:
        """dnsmasq re-reads the hosts file on SIGHUP."""
        if paths.systemd_booted():
            run(["systemctl", "kill", "-s", "HUP", "--kill-whom=main", DNSMASQ_UNIT], check=False)
        else:
            signal_dnsmasq(signal.SIGHUP)

    def _dnsmasq_stop(self) -> None:
        if paths.systemd_booted():
            run(["systemctl", "stop", DNSMASQ_UNIT], check=False)
            run(["systemctl", "reset-failed", DNSMASQ_UNIT], check=False)
            return
        if signal_dnsmasq(signal.SIGTERM):
            deadline = time.monotonic() + 5     # a new one can't bind until it's gone
            while dnsmasq_pid() and time.monotonic() < deadline:
                time.sleep(0.1)

    def _dnsmasq_start(self) -> None:
        """Under systemd a transient unit that restarts it; elsewhere net.sh starts it."""
        if not paths.systemd_booted():
            run(["sh", paths.NET_SCRIPT, "start-dnsmasq"], env=self._env())
            return
        cmd = ["systemd-run", "--unit=" + DNSMASQ_UNIT, "--collect",
               "--description=palemu DHCP/DNS for " + self.cfg.bridge,
               "-p", "Restart=on-failure"]
        for k, v in sorted(self._env().items()):
            cmd.append("--setenv={}={}".format(k, v))
        cmd += ["sh", paths.NET_SCRIPT, "run-dnsmasq"]
        run(cmd)

    def write_hosts(self, entries: list) -> None:
        """dnsmasq's DHCP hosts: each instance's MAC and fixed address."""
        os.makedirs(paths.RUN_DIR, exist_ok=True)
        tmp = paths.DHCP_HOSTS_FILE + ".tmp"
        with open(tmp, "w") as f:
            f.write(dhcp_hosts_text(entries))
        os.replace(tmp, paths.DHCP_HOSTS_FILE)

    def ensure_up(self, hosts: list) -> None:
        """hosts: iterable of (mac, ip) for every known instance."""
        with self.lock:
            self.write_hosts(hosts)
            if self.is_up():
                self._dnsmasq_reload()
                # a reload of the host's firewall (firewalld, ufw, Docker) can drop any of our rules
                run(["sh", paths.NET_SCRIPT, "refresh"], env=self._env(), check=False)
                self.sync_firewall()
                return
            bad = self.cfg.overlapping_routes()
            if bad and self.cfg.auto:
                free = self.cfg.free_subnet()
                if free:
                    log.info("subnet %s is in use (%s): moving instances to %s",
                             self.cfg.network, ", ".join(bad), free)
                    remap = self.cfg.move_to(free)
                    write_auto_subnet(free)
                    self.write_hosts([(mac, remap(ip)) for mac, ip in hosts])
                    if self.on_move:
                        self.on_move()
                    bad = []
            if bad:
                raise RuntimeError("subnet {} overlaps existing routes ({}); set another subnet in {}"
                                   .format(self.cfg.network, ", ".join(bad), paths.CONFIG_FILE))
            log.info("bringing up network %s on %s", self.cfg.network, self.cfg.bridge)
            self._dnsmasq_stop()
            with open(paths.NET_ENV_FILE, "w") as f:  # lets uninstall.sh tear down a custom setup
                f.write(self.cfg.env_file_text())
            run(["sh", paths.NET_SCRIPT, "setup"], env=self._env())
            self._dnsmasq_start()
            self.sync_firewall()

    def sync_firewall(self) -> None:
        """Our rules in the host's own blocking chains: taken out, then put back if the admin allowed
        it (SetHostFirewall). Otherwise the chains are noted in blockers, for GetInfo."""
        ruleset = nft_ruleset()
        if ruleset is None:
            self.blockers = []
            return
        run(["sh", paths.NET_SCRIPT, "close-firewall"], check=False)
        try:
            with open(os.path.join(paths.RUN_DIR, "network_up")) as f:
                backend = f.read().strip()      # where net.sh put our own rules
        except OSError:
            backend = ""
        blockers = firewall_blockers(ruleset, backend)
        if blockers and firewall_consent() == "allow":
            log.info("opening the host's firewall for %s: %s", self.cfg.bridge, blockers)
            for cmd in opening_rules(blockers, self.cfg.bridge):
                run(cmd, check=False)
            blockers = []
        elif blockers:
            log.warning("the host's firewall blocks devices' network: %s", blockers)
        self.blockers = blockers

    def write_names(self, entries: list) -> None:
        """Our block in /etc/hosts: [(ip, "palemu-<name>")], so adb shows instances by name.
        Rewritten in place: a new file would lose its owner, ACLs and SELinux label, and can't
        replace a bind-mounted /etc/hosts."""
        try:
            with open("/etc/hosts", "r+") as f:
                old = f.read()
                new = etc_hosts_text(old, entries)
                if new != old:
                    f.seek(0)
                    f.write(new)
                    f.truncate()
        except OSError as e:
            log.warning("cannot update /etc/hosts with instance names: %s", e)

    def reload_hosts(self, hosts: list) -> None:
        with self.lock:
            self.write_hosts(hosts)
            if self.is_up():
                self._dnsmasq_reload()

    def ensure_down(self, unused: Optional[Callable[[], bool]] = None) -> None:
        """unused: checked under the lock, so an instance starting meanwhile (its ensure_up waits
        for the lock) either keeps the network or brings it up again afterwards."""
        with self.lock:
            if unused is not None and not unused():
                return
            log.info("taking down network %s", self.cfg.bridge)
            self._dnsmasq_stop()
            self.blockers = []
            run(["sh", paths.NET_SCRIPT, "teardown", "force"], env=self._env(), check=False)

    def ip_for(self, inst) -> str:
        return str(self.cfg.ip_for_index(inst.index))

    def isolate(self, veth: str) -> None:
        """Keep an instance's port from talking to the others' on the bridge."""
        if self.cfg.isolate and os.path.isdir("/sys/class/net/" + veth):
            run(["bridge", "link", "set", "dev", veth, "isolated", "on"], check=False)
