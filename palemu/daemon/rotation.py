# SPDX-License-Identifier: GPL-3.0-or-later
"""Android's display rotation, passed to the device's window as it changes."""
import os
import select
import subprocess
import time

from .. import paths
from ..instance import Instance
from .util import lxc_state


# Waydroid pins the display to the user rotation (no sensors), so apps wanting the other orientation
# are letterboxed. In the full-UI window (active_apps "Waydroid") let it follow them, like a phone;
# an app's own window (single- or multi-window mode) doesn't turn, so there it stays pinned. Checks
# every half second and prints the rotation (Surface.ROTATION_*) when it changes: lines every half
# second woke the daemon, session and proxy for nothing. And every 10 s regardless: writing is how
# a loop whose reader died (a daemon restart; KillMode=process leaves lxc-attach) gets SIGPIPE and
# ends. Android 11 names the setting set-fix-to-user-rotation and has no "default" (its own is
# "enabled").
ROTATION_LOOP = """
last= shown= n=0
while :; do
  m=default old=enabled
  [ "$(getprop waydroid.active_apps)" = Waydroid ] && [ "$(getprop persist.waydroid.multi_windows)" != true ] \\
    && m=disabled old=disabled
  r=$(dumpsys window displays 2>/dev/null | grep -m1 -o 'mRotation=[0-3]')
  if [ -n "$r" ] && [ "$m" != "$last" ]; then
    wm fixed-to-user-rotation $m >/dev/null 2>&1 || wm set-fix-to-user-rotation $old >/dev/null 2>&1
    wm set-ignore-orientation-request false >/dev/null 2>&1
    last=$m
  fi
  n=$((n + 1))
  if [ -n "$r" ] && { [ "$r" != "$shown" ] || [ $n -ge 20 ]; }; then
    echo "${r#mRotation=}"
    shown=$r n=0
  fi
  sleep 0.5
done
"""


def watch_rotation(inst: Instance, fd: int) -> None:
    """Write Android's display rotation to fd (the session's pipe to its proxy) when it changes,
    for as long as the pipe has a reader: across Android reboots too. Runs in a thread."""
    os.set_blocking(fd, False)          # a reader that falls behind loses lines, never blocks us
    gone = select.poll()
    gone.register(fd, select.POLLERR)   # a pipe whose reader closed
    cmd = ["lxc-attach", "-P", paths.LXC_PATH, "-n", inst.container, "--clear-env",
           "--set-var", "PATH=/system/bin:/system/xbin:/vendor/bin", "--", "/system/bin/sh", "-c", ROTATION_LOOP]
    try:
        while not gone.poll(0):
            if lxc_state(inst.id) in ("RUNNING", "FROZEN"):
                # its own pipe: lxc-attach chowns/chmods its stdio, never the caller's fd
                p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL)
                try:
                    # lines come only on a change, none while frozen: wake for a reader gone too
                    ev = select.poll()
                    ev.register(fd, select.POLLERR)
                    ev.register(p.stdout, select.POLLIN)
                    while True:
                        if fd in dict(ev.poll()):
                            return          # the reader is gone
                        data = os.read(p.stdout.fileno(), 4096)
                        if not data:
                            break           # Android stopped or rebooted
                        try:
                            os.write(fd, data)
                        except BlockingIOError:
                            pass
                except OSError:             # EPIPE: the proxy is gone
                    return
                finally:
                    p.kill()
                    p.wait()
                    p.stdout.close()
            time.sleep(2)
    finally:
        os.close(fd)
