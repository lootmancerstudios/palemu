# SPDX-License-Identifier: GPL-3.0-or-later
"""Filesystem locations and fixed names used by palemu."""
import os
import sys
from typing import Optional

PKG_DIR = os.path.dirname(os.path.realpath(__file__))
# Repo checkout and installed layout both keep data/ next to the package.
DATA_DIR = os.environ.get("PALEMU_DATA", os.path.join(os.path.dirname(PKG_DIR), "data"))
# The libgbinder we ship (installed layout only; a checkout uses the system one)
GBINDER_LIB = os.path.join(os.path.dirname(PKG_DIR), "lib", "libgbinder.so.1")

STATE_DIR = "/var/lib/palemu"
INSTANCES_DIR = STATE_DIR + "/instances"
LXC_PATH = STATE_DIR + "/lxc"
IMAGES_DIR = STATE_DIR + "/images"
RUN_DIR = "/run/palemu"
NET_ENV_FILE = RUN_DIR + "/net.env"
DHCP_HOSTS_FILE = RUN_DIR + "/dhcp-hosts"
CONFIG_FILE = "/etc/palemu/daemon.conf"
AUTO_SUBNET_FILE = STATE_DIR + "/subnet"
DAEMON_LOG = "/var/log/palemu.log"       # without systemd's journal
# Where runit looks for its services: Artix, Void, others (install.sh links ours into one of the first two)
RUNIT_DIRS = ("/run/runit/service", "/var/service", "/etc/service", "/service")
# "allow" or "deny" opening the host's own firewall for the bridge (none yet: ask)
FIREWALL_CONSENT_FILE = STATE_DIR + "/host-firewall"

STOCK_WORK = "/var/lib/waydroid"
STOCK_CFG = STOCK_WORK + "/waydroid.cfg"
STOCK_OVERLAY = STOCK_WORK + "/overlay"
STOCK_HOST_PERMS = STOCK_WORK + "/host-permissions"

NET_SCRIPT = os.path.join(DATA_DIR, "palemu-net.sh")
POSTSTOP_SCRIPT = os.path.join(DATA_DIR, "palemu-poststop.sh")
NET_UP_SCRIPT = os.path.join(DATA_DIR, "palemu-netup.sh")
PIDLIMIT_SCRIPT = os.path.join(DATA_DIR, "palemu-pidlimit.sh")
# Leaves the shared folder uncached in Android 13 and later (daemon/sharing.py; built by scripts/overlay)
SHARED_OVERLAY = os.path.join(DATA_DIR, "overlay", "PalemuSharedFolder.apk")


ADB_PORT = 5555                 # adbd's in every device

DBUS_NAME = "com.palemu.Manager"
DBUS_PATH = "/com/palemu/Manager"
DBUS_IFACE = "com.palemu.Manager1"


CGROUP_V2_NEEDED = ("Palemu needs the unified cgroup hierarchy (cgroup v2). On OpenRC, set "
                    "rc_cgroup_mode=\"unified\" in /etc/rc.conf and reboot.")


def python_module(module: str, python: Optional[str] = None) -> list:
    """The start of a command line running one of this package's modules in a new Python.

    -P keeps the current directory off sys.path: python3 -m puts it first otherwise, and a
    palemu/ folder there would be imported in place of this copy.
    """
    return [python or sys.executable, "-P", "-m", module]


def systemd_booted() -> bool:
    """systemd is the init system (what sd_booted() checks)."""
    return os.path.isdir("/run/systemd/system")


def instance_dir(iid: str) -> str:
    return os.path.join(INSTANCES_DIR, iid)


def container_name(iid: str) -> str:
    return "plm-" + iid


def lxc_dir(iid: str) -> str:
    return os.path.join(LXC_PATH, container_name(iid))


def staging_dir(iid: str) -> str:
    """Where the daemon binds a running device's session sockets, root-owned."""
    return os.path.join(RUN_DIR, "instances", iid)


def user_runtime_dir(iid: str, xdg_runtime_dir: Optional[str] = None) -> str:
    """A device's session's own runtime directory: its proxy's socket, the NVIDIA renderer's."""
    base = xdg_runtime_dir or os.environ.get("XDG_RUNTIME_DIR") or "/run/user/{}".format(os.getuid())
    return os.path.join(base, "palemu", iid)


def _xdg(variable: str, default: str) -> str:
    """One of the user's base directories (XDG): the variable's, else default under home."""
    return os.environ.get(variable) or os.path.expanduser(default)


def user_state_dir() -> str:
    """Where the user's sessions keep what they must remember from one run to the next."""
    return os.path.join(_xdg("XDG_STATE_HOME", "~/.local/state"), "palemu")


def user_cache_dir() -> str:
    """Logs of the user's sessions and their windows, and what is fetched to be looked at again."""
    return os.path.join(_xdg("XDG_CACHE_HOME", "~/.cache"), "palemu")


def session_log_path(iid: str) -> str:
    """A device's session's log where there is no journal (client.run_unit writes it)."""
    return os.path.join(user_cache_dir(), "session-{}.log".format(iid))


def window_log_path(iid: str) -> str:
    """A device window's own log (its proxy's)."""
    return os.path.join(user_cache_dir(), "proxy-{}.log".format(iid))


def user_config_dir() -> str:
    """The user's own choices: controls, places, whether to look for updates."""
    return os.path.join(_xdg("XDG_CONFIG_HOME", "~/.config"), "palemu")


def user_data_dir() -> str:
    """What Palemu makes for the user's desktop, such as the apps' icons."""
    return os.path.join(_xdg("XDG_DATA_HOME", "~/.local/share"), "palemu")


def user_applications_dir() -> str:
    return os.path.join(_xdg("XDG_DATA_HOME", "~/.local/share"), "applications")


def module_env() -> dict:
    """This environment, with this copy of Palemu first on PYTHONPATH: for running one of its
    modules as a program of its own (paths.python_module)."""
    env = dict(os.environ)
    env["PYTHONPATH"] = os.path.dirname(PKG_DIR) + os.pathsep + env.get("PYTHONPATH", "")
    return env


def safe_name(name: str, fallback: str) -> str:
    """name as a file name: letters, digits, "-", "_", " " and "." kept, anything else "_";
    fallback when nothing is left."""
    return "".join(c if c.isalnum() or c in "-_ ." else "_" for c in name).strip(" .") or fallback
