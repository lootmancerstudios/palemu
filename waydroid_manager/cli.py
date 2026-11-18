# SPDX-License-Identifier: GPL-3.0-or-later
"""waydroid-manager command line interface."""
import argparse
import os
import shutil
import stat
import subprocess
import sys
import time

from . import __version__, catalog, paths
from .client import (Daemon, DaemonError, daemon_command, platform_service, start_session, statusbar_service,
                     stop_session, session_active)
from .instance import SETTINGS, RESTART_SETTINGS

ACTIVE = ("RUNNING", "FROZEN")


def die(msg, code=1):
    print("error: " + str(msg), file=sys.stderr)
    sys.exit(code)


def daemon():
    try:
        return Daemon()
    except DaemonError as e:
        cmd = daemon_command("start")
        die("{}\nIs it installed and running?{}".format(e, " (sudo {})".format(" ".join(cmd)) if cmd else ""))


def wait_state(d, iid, wanted, timeout=120):
    deadline = time.time() + timeout
    last = ""
    while time.time() < deadline:
        try:
            last = d.get(iid)["state"]
        except DaemonError:
            last = "?"
        if last in wanted:
            return last
        if not session_active(iid) and last == "STOPPED" and "STOPPED" not in wanted:
            # the session exited (e.g. failed to start)
            time.sleep(1)
            if not session_active(iid):
                return last
        time.sleep(0.5)
    return last


def stop_stock():
    """#0 runs on stock Waydroid's data: stock Waydroid itself must not run alongside it."""
    from . import stockctl
    if stockctl.status()["session"] == "RUNNING" or stockctl.state() != "STOPPED":
        print("Stopping stock Waydroid (waydroid session stop)...")
        stockctl.stop()


# -- commands --------------------------------------------------------------------

def cmd_list(o):
    d = daemon()
    items = sorted(d.list(), key=lambda x: int(x["index"]))
    from .session import desktop
    desktop.cleanup_launchers([i["id"] for i in items])
    rows = [("#", "NAME", "ANDROID", "STATE", "IP", "SCREEN", "DEVICE", "LIMITS")]
    from . import devices
    for i in items:
        size = "display" if "0" in (i["width"], i["height"]) else "{}x{}".format(i["width"], i["height"])
        screen = "{}@{}".format(size, i["dpi"])
        lim = "{} cpu, {}".format(i["cpus"], i["memory"])
        pin = i.get("pinned") or i["cpuset"]
        if pin:
            lim += ", cpus " + pin
        rows.append((i["id"], i["name"], i.get("android") or "?", i["state"], i["ip"], screen,
                     devices.label(i["device_model"]), lim))
    widths = [max(len(r[c]) for r in rows) for c in range(len(rows[0]))]
    for r in rows:
        print("  ".join(v.ljust(w) for v, w in zip(r, widths)).rstrip())


def settings_from_args(o):
    s = {}
    for key in ("name", "width", "height", "dpi", "cpus", "cpuset", "memory", "close_action", "idle_action",
                "device_model", "zoom", "android"):
        v = getattr(o, key, None)
        if v is not None:
            s[key] = str(v)
    for kv in getattr(o, "prop", None) or []:
        if "=" not in kv:
            die("--prop expects KEY=VALUE")
        k, v = kv.split("=", 1)
        s["prop:" + k] = v
    return s


def _finish_create(d, iid, o, cloned=False):
    info = d.get(iid)
    if not o.no_launcher:
        from .session import desktop
        desktop.write_launcher(iid, info["name"])
    print("Created instance #{} “{}” (IP {}).".format(iid, info["name"], info["ip"]))
    if cloned and not o.keep_ids:
        print("Device identity will be reset on first start. If this is a GAPPS image, register the new\n"
              "GSF ID afterwards: waydroid-manager gsf-id {}  ->  https://www.google.com/android/uncertified".format(iid))
    print("Start it with: waydroid-manager start {}".format(iid))


def cmd_create(o):
    d = daemon()
    try:
        iid = d.create(settings_from_args(o))
    except DaemonError as e:
        die(e)
    _finish_create(d, iid, o)


def cmd_clone(o):
    d = daemon()
    src = o.src
    opts = settings_from_args(o)
    opts["clone_from"] = src
    opts["reset_ids"] = "false" if o.keep_ids else "true"
    if src in ("0", "default"):
        stop_stock()
    if src == "default":
        label = "stock Waydroid"
    else:
        info = d.get(src)
        label = "#{} “{}”".format(src, info["name"])
        if info["state"] != "STOPPED":
            print("Stopping {} first...".format(label))
            stop_session(src)
            if d.get(src)["state"] != "STOPPED":
                d.stop(src)
    print("Cloning {}...".format(label))
    try:
        iid = d.create(opts)
    except DaemonError as e:
        die(e)
    _finish_create(d, iid, o, cloned=True)


def cmd_devices(o):
    from . import devices
    for key, (label, kind, values) in devices.PRESETS.items():
        detail = "{} ({})".format(values["model"], kind) if values else ""
        print("{:18} {:28} {}".format(key, label, detail))


def cmd_delete(o):
    d = daemon()
    if any(iid in ("0", "default") for iid in o.ids):
        die("#0 is your stock Waydroid; it can't be deleted")
    for iid in o.ids:
        if not o.yes:
            ans = input("Delete instance #{} and ALL its data? [y/N] ".format(iid))
            if ans.strip().lower() not in ("y", "yes"):
                continue
        stop_session(iid)
        try:
            d.delete(iid)
        except DaemonError as e:
            die(e)
        from .session import desktop
        desktop.remove_launcher(iid)
        print("Deleted #{}.".format(iid))


def cmd_config(o):
    d = daemon()
    if o.action in (None, "show"):
        info = d.get(o.id)
        for k in SETTINGS:
            print("{:15} {:12} # {}".format(k, info.get(k, ""), SETTINGS[k][2]))
        props = {k[5:]: v for k, v in info.items() if k.startswith("prop:")}
        for k, v in sorted(props.items()):
            print("prop {} = {}".format(k, v))
        return
    if o.action == "get":
        info = d.get(o.id)
        key = o.args[0] if o.args else die("config get KEY")
        print(info.get(key, info.get("prop:" + key, "")))
        return
    values = {}
    if o.action == "set":
        if len(o.args) < 2 or len(o.args) % 2:
            die("config set KEY VALUE [KEY VALUE ...]")
        for k, v in zip(o.args[::2], o.args[1::2]):
            values[k] = v
    elif o.action == "prop":
        if len(o.args) != 2:
            die("config prop KEY VALUE   (empty VALUE removes it)")
        values["prop:" + o.args[0]] = o.args[1]
    try:
        d.set_config(o.id, values)
    except DaemonError as e:
        die(e)
    if "name" in values:
        from .session import desktop
        if os.path.exists(desktop.launcher_path(o.id)):
            desktop.write_launcher(o.id, values["name"])
    state = d.get(o.id)["state"]
    if state in ACTIVE and (set(values) & RESTART_SETTINGS or any(k.startswith("prop:") for k in values)):
        print("Saved. Restart the instance for the change to take effect.")
    else:
        print("Saved.")


def show_full_ui(iid, timeout=60):
    try:
        p = platform_service(iid, timeout=timeout)
    except DaemonError:
        die("Android in #{0} is not responding (it may be booting or shutting down); try again, "
            "or restart it with: waydroid-manager stop {0} && waydroid-manager start {0}".format(iid))
    p.setprop("waydroid.active_apps", "Waydroid")
    p.settingsPutString(2, "policy_control", "null*")
    sb = statusbar_service(iid)
    if sb:  # refresh display contents, as stock does
        sb.expand()
        # Right after boot SystemUI is still animating and can drop the first collapse, leaving
        # the shade down over whatever opens: collapse again once it has settled
        for wait in (0.5, 1.0, 1.5):
            time.sleep(wait)
            sb.collapse()


def ensure_running(d, iid, background=False):
    info = d.get(iid)
    if info["state"] == "FROZEN":
        d.unfreeze(iid)
        return False
    if info["state"] == "RUNNING":
        return False
    if info["state"] not in ("STOPPED",):
        die("instance #{} is {}".format(iid, info["state"]))
    if iid == "0":
        stop_stock()
    start_session(iid, background=background)
    st = wait_state(d, iid, ACTIVE)
    if st not in ACTIVE:
        die("instance #{} failed to start (state {}). See: waydroid-manager log {}".format(iid, st, iid))
    return True


def cmd_start(o):
    d = daemon()
    info = d.get(o.id)
    if info["state"] in ACTIVE:
        if o.background:
            print("#{} is already running.".format(o.id))
            return
        if info["state"] == "FROZEN":
            d.unfreeze(o.id)
        show_full_ui(o.id)
        return
    print("Starting #{}...".format(o.id))
    ensure_running(d, o.id, background=o.background)
    if not o.background:
        show_full_ui(o.id, timeout=o.timeout)
    print("#{} is running (IP {}).".format(o.id, info["ip"]))
    blocked = d.info()
    if blocked.get("firewall") and blocked.get("firewall_consent") == "ask":
        print("Your firewall blocks devices' network ({}).\n{}".format(blocked["firewall"].replace("\n", "; "),
                                                                    FIREWALL_HINT))
    if o.wait:
        cmd_wait(o)


def cmd_show(o):
    d = daemon()
    started = ensure_running(d, o.id)
    # already running may still mean booting (10-20 s): wait for it, as a hung one still errors
    show_full_ui(o.id, timeout=180 if started else 60)


def cmd_stop(o):
    d = daemon()
    ids = [i["id"] for i in d.list() if i["state"] != "STOPPED"] if o.all else o.ids
    if not ids:
        if not o.all:
            die("give an instance id or --all")
        return
    for iid in ids:
        if iid == "0":
            stop_stock()
        stop_session(iid)
        try:
            if d.get(iid)["state"] != "STOPPED":
                d.stop(iid)
        except DaemonError as e:
            die(e)
        print("Stopped #{}.".format(iid))


def cmd_status(o):
    d = daemon()
    if not o.id:
        info = d.info()
        for k, v in info.items():
            print("{:14} {}".format(k, v))
        return
    info = d.get(o.id)
    for k in sorted(info):
        print("{:26} {}".format(k, info[k]))


FIREWALL_HINT = "To let devices through, run: sudo waydroid-manager firewall allow"


def cmd_firewall(o):
    d = daemon()
    if o.answer:
        if os.geteuid() != 0:
            die("changing your firewall needs root: sudo waydroid-manager firewall " + o.answer)
        try:
            d.set_host_firewall(o.answer)
        except DaemonError as e:
            die(e)
    info = d.info()
    consent = info.get("firewall_consent", "ask")
    print("Adding rules for devices to your firewall: " +
          {"allow": "allowed", "deny": "denied", "ask": "not decided yet"}[consent])
    if info.get("firewall"):
        print("Your firewall blocks devices' network:\n  " + info["firewall"].replace("\n", "\n  "))
        if consent != "allow":
            print(FIREWALL_HINT)
    else:
        print("Nothing in your firewall blocks devices' network (checked whenever devices start).")


def cmd_wait(o):
    deadline = time.time() + o.timeout
    d = daemon()
    while time.time() < deadline:
        if d.get(o.id)["state"] not in ACTIVE:
            time.sleep(1)
            continue
        try:
            p = platform_service(o.id, timeout=max(1, int(deadline - time.time())))
            if p.getprop("sys.boot_completed", "") == "1":
                print("#{} has booted.".format(o.id))
                return
        except DaemonError:
            pass
        time.sleep(1)
    die("timed out waiting for #{} to boot".format(o.id))


def cmd_app(o):
    d = daemon()
    if o.subaction == "install":
        if not os.path.isfile(o.apk):
            die("no such file: " + o.apk)
        ensure_running(d, o.id, background=True)
        cmd_wait(argparse.Namespace(id=o.id, timeout=180))
        try:
            print(d.install_apk(o.id, o.apk))
        except DaemonError as e:
            die(e)
        return
    if o.subaction == "launch":
        ensure_running(d, o.id)
        # a launch Android gets before it has booted is lost
        cmd_wait(argparse.Namespace(id=o.id, timeout=180))
        if not getattr(o, "own_window", False):
            # In the instance's full window, with its toolbar: an app in a window of its own loses
            # it, and what it opens of another app (Google's sign-in, a browser) gets no window
            show_full_ui(o.id, timeout=180)
            platform_service(o.id).launchApp(o.package)
            return
        p = platform_service(o.id, timeout=180)
        p.setprop("waydroid.active_apps", o.package)
        p.launchApp(o.package)
        multi = p.getprop("persist.waydroid.multi_windows", "false")
        p.settingsPutString(2, "policy_control", "immersive.status=*" if multi == "false" else "immersive.full=*")
        return
    if d.get(o.id)["state"] not in ACTIVE:
        die("instance #{} is not running".format(o.id))
    if d.get(o.id)["state"] == "FROZEN":
        d.unfreeze(o.id)
    p = platform_service(o.id)
    if o.subaction == "list":
        for app in p.getAppsInfo() or []:
            print("{:50} {}".format(app["packageName"], app["name"]))
    elif o.subaction == "remove":
        if p.removeApp(o.package) != 0:
            die("failed to remove " + o.package)
    elif o.subaction == "intent":
        p.launchIntent(o.action, o.uri)


def cmd_prop(o):
    d = daemon()
    if d.get(o.id)["state"] not in ACTIVE:
        die("instance #{} is not running".format(o.id))
    p = platform_service(o.id)
    if o.subaction == "get":
        print(p.getprop(o.key, "") or "")
    else:
        p.setprop(o.key, o.value)


def cmd_adb(o):
    if not shutil.which("adb"):
        die("adb is not installed")
    ip = daemon().get(o.id)["ip"]
    sub = "connect" if o.subaction == "connect" else "disconnect"
    subprocess.run(["adb", sub, ip + ":5555"])


def root_only(path):
    """Is path, and every directory above it, writable by root alone?"""
    path = os.path.realpath(path)
    while True:
        st = os.stat(path)
        if st.st_uid != 0 or st.st_mode & 0o022 and not (os.path.isdir(path) and st.st_mode & stat.S_ISVTX):
            return False
        parent = os.path.dirname(path)
        if parent == path:
            return True
        path = parent


def reexec_as_root():
    """Run this command again as root. Only from an installed copy: code or a Python the user
    can change would run as root next time anyone typed their password."""
    if os.geteuid() == 0:
        return
    code = os.path.dirname(paths.PKG_DIR)
    python = sys.executable if root_only(sys.executable) else "/usr/bin/python3"
    if not root_only(code) or not root_only(python):
        die("this needs root, and runs only from an installed waydroid-manager ({} can be changed "
            "without root)".format(code))
    os.execvp("sudo", ["sudo", "env", "PYTHONDONTWRITEBYTECODE=1", "PYTHONPATH=" + code,
                       python, "-m", "waydroid_manager"] + sys.argv[1:])


def cmd_shell(o, logcat=False):
    reexec_as_root()
    from .daemon.util import android_attach_env, lxc_state
    if lxc_state(o.id) == "FROZEN":
        subprocess.run(["lxc-unfreeze", "-P", paths.LXC_PATH, "-n", paths.container_name(o.id)])
    elif lxc_state(o.id) != "RUNNING":
        die("instance #{} is not running".format(o.id))
    env = android_attach_env(o.id)
    cmd = ["lxc-attach", "-P", paths.LXC_PATH, "-n", paths.container_name(o.id), "--clear-env"]
    for k, v in env.items():
        cmd += ["--set-var", "{}={}".format(k, v)]
    argv = (["/system/bin/logcat"] + o.args) if logcat else (o.command or ["/system/bin/sh"])
    cmd += ["--"] + argv
    try:
        mode = stat.S_IMODE(os.fstat(sys.stdout.fileno()).st_mode)
    except OSError:
        mode = None
    interactive = sys.stdin.isatty() and sys.stdout.isatty()
    try:
        if interactive:
            rc = subprocess.run(cmd).returncode
        else:
            # lxc-attach chowns/chmods its stdio: give it pipes, not the caller's files
            p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL if sys.stdin.isatty() else subprocess.PIPE,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            out, err = p.communicate(None if sys.stdin.isatty() else sys.stdin.buffer.read())
            sys.stdout.buffer.write(out)
            sys.stdout.flush()
            sys.stderr.buffer.write(err)
            rc = p.returncode
    except KeyboardInterrupt:
        rc = 130
    finally:
        if mode is not None:  # lxc-attach changes our stdout's mode
            try:
                os.fchmod(sys.stdout.fileno(), mode)
            except OSError:
                pass
    sys.exit(rc)


def cmd_log(o):
    if o.id and o.window:
        import signal as _signal
        out = subprocess.run(["pgrep", "-f", "waydroid_manager.session.wlproxy .*--id {} ".format(o.id)],
                             capture_output=True, text=True).stdout.split()
        for pid in out:
            os.kill(int(pid), _signal.SIGUSR1)
        time.sleep(0.5)
        path = os.path.join(paths.user_cache_dir(), "wlproxy-{}.log".format(o.id))
        if not os.path.exists(path):
            die("no window log for #{} (has it been started?)".format(o.id))
        os.execvp("tail", ["tail", "-n", str(max(o.lines, 400)), path])
    if not paths.systemd_booted():      # no journal: the session's log (client.run_unit) or the daemon's
        path = os.path.join(paths.user_cache_dir(), "session-{}.log".format(o.id)) if o.id else paths.DAEMON_LOG
        os.execvp("tail", ["tail", "-n", str(o.lines)] + (["-f"] if o.follow else []) + [path])
    if o.id:
        os.execvp("journalctl", ["journalctl", "--user", "-u", "waydroid-manager-session-{}".format(o.id),
                                 "-n", str(o.lines)] + (["-f"] if o.follow else []))
    os.execvp("journalctl", ["journalctl", "-u", "waydroid-manager", "-n", str(o.lines)] + (["-f"] if o.follow else []))


def cmd_images(o):
    d = daemon()
    if o.subaction == "update":
        print("Looking for newer builds of your devices' Android versions (downloads can take a while)...")
        done = d.update_images()
        print("Updated: Android " + ", ".join(done.split(",")) if done else "Everything is up to date.")
        return
    rows = [("SET", "ANDROID", "SIZE", "USED BY")]
    for i in sorted(d.images(), key=lambda i: (i.get("android", ""), i.get("built", ""))):
        android = i.get("android") or ("stock" if i.get("stock") == "true" else "?")
        users = " ".join("#" + u for u in i["used_by"].split(",") if u) or "-"
        rows.append((i["id"] + (" (stock)" if i["current"] == "true" else ""), android,
                     "{:.1f} GB".format(int(i["size"]) / 1024 ** 3), users))
    widths = [max(len(r[c]) for r in rows) for c in range(len(rows[0]))]
    for r in rows:
        print("  ".join(v.ljust(w) for v, w in zip(r, widths)).rstrip())


def cmd_wallpaper(o):
    d = daemon()
    if not o.clear and not o.image:
        die("give an image, or --clear")
    try:
        d.set_wallpaper(o.id, None if o.clear else os.path.abspath(o.image))
    except OSError as e:
        die(e)
    except DaemonError as e:
        die(e)
    print("Saved. Shown at the next start, until a wallpaper is picked inside Android.")


def cmd_gsf(o):
    gid = daemon().gsf_id(o.id)
    if not gid:
        die("no GSF ID yet (is it a GAPPS image, running and booted? Google services may need a minute)")
    print(gid)
    print("Register it at https://www.google.com/android/uncertified to use the Play Store.", file=sys.stderr)


def cmd_doctor(o):
    ok = True

    def check(cond, good, bad):
        nonlocal ok
        print(("  [ok]   " + good) if cond else ("  [!!]   " + bad))
        ok &= bool(cond)

    from . import stock
    try:
        v = stock.version()
        check(stock.check_version() is None, "stock Waydroid " + v, stock.check_version() or "")
    except RuntimeError as e:
        check(False, "", str(e))
    check(os.path.exists("/dev/binderfs/binder-control"), "binderfs mounted", "binderfs not mounted (daemon mounts it on start)")
    shipped = os.path.isfile(paths.GBINDER_LIB)
    check("aidl6" in stock.known_sm_protocols(),
          "libgbinder ({}) speaks Android 15-17's protocols".format("shipped" if shipped else "system"),
          "libgbinder lacks Android 15-17's protocols: apps can't be installed there "
          "(run packaging/build-libgbinder.sh, then scripts/install.sh)")
    check(os.path.exists("/sys/fs/cgroup/cgroup.controllers"), "cgroup v2", paths.CGROUP_V2_NEEDED)
    check(shutil.which("lxc-start"), "LXC installed", "LXC not installed")
    check(shutil.which("dnsmasq"), "dnsmasq installed", "dnsmasq not installed")
    check(shutil.which("openssl"), "openssl installed",
          "openssl missing: apps with web content can crash on Android 16 and 17")
    if not os.environ.get("WAYLAND_DISPLAY") and os.environ.get("DISPLAY"):
        check(shutil.which("weston"), "X11 session: devices open in a Weston window",
              "X11 session: install weston to run devices")
        check(shutil.which("xclip"), "xclip installed", "xclip missing: no clipboard sharing")
    else:
        check(os.environ.get("WAYLAND_DISPLAY"), "Wayland session", "WAYLAND_DISPLAY not set")
        check(shutil.which("wl-copy"), "wl-clipboard installed", "wl-clipboard missing: no clipboard sharing")
    from ctypes.util import find_library
    from . import gpu
    node = gpu.host_gpu()
    if gpu.nvidia_display() or (not node and any(g.driver == "nvidia" for g in gpu.gpus())):
        where = "the desktop is on NVIDIA" if gpu.nvidia_display() else "no GPU shows the desktop"
        check(os.path.exists("/dev/nvidiactl"), where + ": devices render on NVIDIA (Graphics: auto)",
              where + ", and NVIDIA's proprietary driver is missing: devices render in software")
        check(find_library("epoxy") and find_library("gbm"), "libepoxy and libgbm (NVIDIA's renderer, other GPUs' frames)",
              "libepoxy or libgbm missing: NVIDIA's renderer can't run, nor another GPU's frames show")
    else:
        check(True, "devices render on {} (Graphics: auto)".format(node) if node else
              "no usable GPU: devices render in software", "")
    for g in gpu.gpus():
        check(True, "{} ({}): config <id> set gpu {}".format(g.label, g.driver, g.pci), "")
    check(gpu.vkms_supported(), "vkms module with configfs (rendering on NVIDIA, Android 14 and 17 in software)",
          "no vkms module with configfs (Linux 6.19+): no rendering on NVIDIA, nor Android 14 and 17 in software")
    for mod, needs in (("videodev", "Android 17"), ("squashfs", "Android 15's image"),
                       ("erofs", "Android 16 and 17's images")):
        check(subprocess.run(["modinfo", mod], capture_output=True).returncode == 0,
              "{} module ({})".format(mod, needs), "no {} module: {} can't run".format(mod, needs))
    try:
        info = Daemon().info()
        check(True, "daemon {} running".format(info["version"]), "")
        check(not info["warnings"], "no warnings", info["warnings"])
        check(info["image"], "image store: " + (info["image"] or ""), "no image set yet: run 'waydroid-manager images update'")
        from .netconfig import NetConfig
        cfg = NetConfig.load()
        bad = cfg.overlapping_routes()
        free = cfg.free_subnet() if bad and cfg.auto else None
        check(not bad or free, "subnet {} is free".format(info["subnet"]) if not bad else
              "subnet {} is in use; devices move to {} when they next start".format(info["subnet"], free),
              "subnet overlaps: " + ", ".join(bad))
        check(not info.get("firewall"), "your firewall lets devices through (checked whenever devices start)",
              "your firewall blocks devices' network ({}). {}".format(info.get("firewall", "").replace("\n", "; "),
                                                                      FIREWALL_HINT))
    except DaemonError as e:
        check(False, "", "daemon not reachable: {}".format(e))
    sys.exit(0 if ok else 1)


def cmd_session(o):
    from .session.main import main
    sys.exit(main(o.id, background=o.background))


def cmd_gui(o):
    from .gui.app import main
    sys.exit(main())


# -- parser ----------------------------------------------------------------------

def add_settings(p, create=True):
    p.add_argument("--name", help="display name")
    if create:
        p.add_argument("--android", choices=tuple(catalog.VERSIONS),
                       help="Android version (default {}; a new version is downloaded first)".format(catalog.DEFAULT))
    p.add_argument("--width", type=int, help="Android's screen width in px (0 with --height 0: match the display)")
    p.add_argument("--height", type=int, help="Android's screen height in px")
    p.add_argument("--dpi", type=int, help="screen density")
    p.add_argument("--cpus", help="CPU limit in cores (default 2)")
    p.add_argument("--cpuset", help="pin to host CPUs (e.g. 0-3; all = not pinned)")
    p.add_argument("--memory", help="memory limit (default 4G)")
    p.add_argument("--device", dest="device_model", help="device model preset (see 'waydroid-manager devices')")
    p.add_argument("--zoom", help="window zoom in %% or 'auto'")
    p.add_argument("--close-action", dest="close_action", choices=("stop", "freeze", "none"))
    p.add_argument("--idle-action", dest="idle_action", choices=("stop", "freeze", "none"))
    p.add_argument("--prop", action="append", metavar="KEY=VALUE", help="Android property override")
    p.add_argument("--no-launcher", action="store_true", help="don't create a desktop launcher")


def parser():
    p = argparse.ArgumentParser(prog="waydroid-manager",
                                description="Create and run Android devices with Waydroid (Android 11 to 17).")
    p.add_argument("-V", "--version", action="version", version="waydroid-manager " + __version__)
    sub = p.add_subparsers(dest="cmd", metavar="COMMAND")

    sub.add_parser("list", help="list instances").set_defaults(fn=cmd_list)

    c = sub.add_parser("create", help="create a fresh instance on the Android version you pick (gets the next free number)")
    add_settings(c)
    c.set_defaults(fn=cmd_create)

    c = sub.add_parser("clone", help="copy an instance (0 or 'default' = stock Waydroid) with its apps, "
                                     "data and settings into a new one")
    c.add_argument("src", help="instance number or name; 0 or 'default' is stock Waydroid")
    c.add_argument("--keep-ids", action="store_true", help="keep the source's device identity and Google sign-in (Google may see a stolen session)")
    add_settings(c, create=False)   # a copy runs its source's Android
    c.set_defaults(fn=cmd_clone)

    c = sub.add_parser("delete", help="delete instances and their data")
    c.add_argument("ids", nargs="+")
    c.add_argument("-y", "--yes", action="store_true")
    c.set_defaults(fn=cmd_delete)

    c = sub.add_parser("config", help="show or change instance settings")
    c.add_argument("id")
    c.add_argument("action", nargs="?", choices=("show", "get", "set", "prop"))
    c.add_argument("args", nargs="*")
    c.set_defaults(fn=cmd_config)

    c = sub.add_parser("start", help="start an instance and open its window (0 or 'default' = stock Waydroid)")
    c.add_argument("id")
    c.add_argument("--background", action="store_true", help="don't open the window")
    c.add_argument("--wait", action="store_true", help="wait until Android has booted")
    c.add_argument("--timeout", type=int, default=180)
    c.set_defaults(fn=cmd_start)

    c = sub.add_parser("show", help="show an instance's window (starting it if needed)")
    c.add_argument("id")
    c.set_defaults(fn=cmd_show)

    c = sub.add_parser("stop", help="stop instances")
    c.add_argument("ids", nargs="*")
    c.add_argument("--all", action="store_true")
    c.set_defaults(fn=cmd_stop)

    c = sub.add_parser("status", help="daemon or instance status")
    c.add_argument("id", nargs="?")
    c.set_defaults(fn=cmd_status)

    c = sub.add_parser("wait", help="wait until an instance has booted")
    c.add_argument("id")
    c.add_argument("--timeout", type=int, default=180)
    c.set_defaults(fn=cmd_wait)

    c = sub.add_parser("app", help="manage apps in an instance")
    asub = c.add_subparsers(dest="subaction", required=True)
    x = asub.add_parser("install")
    x.add_argument("id")
    x.add_argument("apk")
    x = asub.add_parser("remove")
    x.add_argument("id")
    x.add_argument("package")
    x = asub.add_parser("launch", help="open an app in the instance's window")
    x.add_argument("id")
    x.add_argument("package")
    x.add_argument("--own-window", action="store_true",
                   help="in a window of the app's own, without the toolbar (what it opens of other apps may not show)")
    x = asub.add_parser("list")
    x.add_argument("id")
    x = asub.add_parser("intent")
    x.add_argument("id")
    x.add_argument("action")
    x.add_argument("uri")
    c.set_defaults(fn=cmd_app)

    c = sub.add_parser("prop", help="get/set Android properties at runtime")
    psub = c.add_subparsers(dest="subaction", required=True)
    x = psub.add_parser("get")
    x.add_argument("id")
    x.add_argument("key")
    x = psub.add_parser("set")
    x.add_argument("id")
    x.add_argument("key")
    x.add_argument("value")
    c.set_defaults(fn=cmd_prop)

    c = sub.add_parser("adb", help="connect adb to an instance")
    c.add_argument("subaction", choices=("connect", "disconnect"))
    c.add_argument("id")
    c.set_defaults(fn=cmd_adb)

    c = sub.add_parser("shell", help="root shell inside an instance (uses sudo)")
    c.add_argument("id")
    c.add_argument("command", nargs=argparse.REMAINDER)
    c.set_defaults(fn=cmd_shell)

    c = sub.add_parser("logcat", help="Android logcat of an instance (uses sudo)")
    c.add_argument("id")
    c.add_argument("args", nargs=argparse.REMAINDER)
    c.set_defaults(fn=lambda o: cmd_shell(o, logcat=True))

    c = sub.add_parser("log", help="session log of an instance, or the daemon log")
    c.add_argument("id", nargs="?")
    c.add_argument("-n", "--lines", type=int, default=60)
    c.add_argument("-f", "--follow", action="store_true")
    c.add_argument("--window", action="store_true", help="dump and show the window proxy's state and recent messages")
    c.set_defaults(fn=cmd_log)

    c = sub.add_parser("images", help="Android images: list them, or fetch newer builds")
    c.add_argument("subaction", choices=("list", "update"))
    c.set_defaults(fn=cmd_images)

    c = sub.add_parser("wallpaper", help="set an instance's default wallpaper (JPEG or PNG)")
    c.add_argument("id")
    c.add_argument("image", nargs="?")
    c.add_argument("--clear", action="store_true", help="back to Android's own")
    c.set_defaults(fn=cmd_wallpaper)

    c = sub.add_parser("gsf-id", help="print the Google Services Framework ID (for Play Store registration)")
    c.add_argument("id")
    c.set_defaults(fn=cmd_gsf)

    sub.add_parser("doctor", help="check the host setup").set_defaults(fn=cmd_doctor)
    c = sub.add_parser("firewall", help="whether your firewall blocks devices' network; allow (or deny) adding "
                                         "rules that let them through (needs root)")
    c.add_argument("answer", nargs="?", choices=("allow", "deny"))
    c.set_defaults(fn=cmd_firewall)
    sub.add_parser("devices", help="list device model presets").set_defaults(fn=cmd_devices)

    c = sub.add_parser("session", help=argparse.SUPPRESS)
    c.add_argument("id")
    c.add_argument("--background", action="store_true")
    c.set_defaults(fn=cmd_session)

    sub.add_parser("gui", help="open the instance manager window").set_defaults(fn=cmd_gui)
    return p


def resolve_refs(o):
    """Turn instance references (number, name, 'default'/0) into ids."""
    if not any(getattr(o, a, None) for a in ("id", "ids", "src")):
        return
    d = daemon()
    if getattr(o, "id", None):
        o.id = d.resolve(o.id)
    if getattr(o, "ids", None):
        o.ids = [d.resolve(r) for r in o.ids]
    if getattr(o, "src", None):
        o.src = d.resolve(o.src)


def main(argv=None):
    p = parser()
    o = p.parse_args(argv)
    if not getattr(o, "fn", None):
        p.print_help()
        return 0
    try:
        if o.cmd not in ("session",):
            resolve_refs(o)
        o.fn(o)
    except DaemonError as e:
        die(e)
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
