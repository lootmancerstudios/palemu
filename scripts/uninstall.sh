#!/bin/sh
# SPDX-License-Identifier: GPL-3.0-or-later
# Uninstall palemu.  Usage: sudo uninstall.sh [--purge] [PREFIX]
#   --purge      also delete every instance (all their Android data) and the image store
#   --stop-only  only stop everything and remove per-user launchers (the .deb's prerm)
#   --undo-setup also undo what scripts/setup.sh added (its record in /var/lib/palemu): the
#                Waydroid repository, its key and pin, the binder autoload file, services it switched;
#                the packages it installed are listed with the command to remove them
# install.sh copies this script to PREFIX/lib/palemu/uninstall.sh (the GUI runs
# it from there through pkexec); PREFIX then defaults to the one it was installed to.
# A .deb install is removed through apt, whose prerm calls back into --stop-only.
set -u

PURGE=0
STOP_ONLY=0
UNDO_SETUP=0
while [ $# -gt 0 ]; do
    case "$1" in
        --purge) PURGE=1; shift ;;
        --stop-only) STOP_ONLY=1; shift ;;
        --undo-setup) UNDO_SETUP=1; shift ;;
        *) break ;;
    esac
done
SELF_DIR="$(cd "$(dirname "$0")" && pwd)"
case "$SELF_DIR" in
    */lib/palemu) DEFAULT_PREFIX="${SELF_DIR%/lib/palemu}" ;;
    *) DEFAULT_PREFIX=/usr ;;
esac
PREFIX="${1:-$DEFAULT_PREFIX}"
LIBDIR="$PREFIX/lib/palemu"
STATE=/var/lib/palemu
RUNDIR=/run/palemu

[ "$(id -u)" = 0 ] || { echo "run as root: sudo $0" >&2; exit 1; }
if [ -d /etc/runit/sv ]; then
    SV_DIR=/etc/runit/sv; SV_LINKS=/run/runit/service       # Artix
else
    SV_DIR=/etc/sv; SV_LINKS=/var/service                   # Void
fi
DAEMON_RE='-m palemu\.daemon\.main'

# mounts at or below a directory, deepest first
mounts_under() {
    awk -v d="$1" '$2 == d || index($2, d "/") == 1 {print $2}' /proc/self/mounts | sort -r
}

stop_all() {
    echo "Stopping instances"
    for c in $(lxc-ls -P "$STATE/lxc" --active 2>/dev/null); do
        # through the daemon first: it unmounts and cleans up after the container
        if pgrep -f -- "$DAEMON_RE" >/dev/null && [ -x "$PREFIX/bin/palemu" ]; then
            timeout 60 "$PREFIX/bin/palemu" stop "${c#plm-}" >/dev/null 2>&1
        fi
        lxc-unfreeze -P "$STATE/lxc" -n "$c" 2>/dev/null
        lxc-stop -P "$STATE/lxc" -n "$c" -k 2>/dev/null
    done
    systemctl disable --now palemu.service 2>/dev/null
    if [ -f /etc/init.d/palemu ]; then
        rc-service palemu stop >/dev/null 2>&1
        rc-update del palemu >/dev/null 2>&1
    fi
    if [ -e "$SV_LINKS/palemu" ]; then
        sv stop "$SV_LINKS/palemu" >/dev/null 2>&1
        rm -f "$SV_LINKS/palemu"
    fi
    pkill -f -- "$DAEMON_RE" 2>/dev/null    # D-Bus started it (no systemd, OpenRC or runit)
    systemctl stop palemu-dnsmasq.service 2>/dev/null
    pid="$(cat "$RUNDIR/dnsmasq.pid" 2>/dev/null)" && [ "$(cat "/proc/$pid/comm" 2>/dev/null)" = dnsmasq ] &&
        kill "$pid"     # without systemd it runs on its own
    # the daemon's hardware helpers (KillMode=process leaves them to us) and the per-user
    # instance sessions, which normally exit on their own once their instance stops
    pkill -f -- '-m palemu\.daemon\.hwhelper ' 2>/dev/null
    for uid in $(loginctl list-users --no-legend 2>/dev/null | awk '{print $1}'); do
        user="$(id -nu "$uid" 2>/dev/null)" || continue
        systemctl --user -M "$user@" stop 'palemu-session-*.service' 2>/dev/null
    done
    pkill -f -- '-m palemu session ' 2>/dev/null     # without systemd --user

    echo "Removing the network"
    if [ -x "$LIBDIR/data/palemu-net.sh" ]; then
        set -a
        [ -f "$RUNDIR/net.env" ] && . "$RUNDIR/net.env"
        set +a
        sh "$LIBDIR/data/palemu-net.sh" teardown force
    fi

    # Unmount anything left behind
    for mp in $(mounts_under "$STATE") $(mounts_under "$RUNDIR"); do
        umount "$mp" 2>/dev/null || umount -l "$mp"
    done

    # the hidden device software rendering used
    if [ -d /sys/kernel/config/vkms/palemu ]; then
        echo 0 > /sys/kernel/config/vkms/palemu/enabled
        rm -f /sys/kernel/config/vkms/palemu/*/*/possible_*/*
        rmdir /sys/kernel/config/vkms/palemu/*/* /sys/kernel/config/vkms/palemu
    fi

    # Instance #0 runs on stock Waydroid's data with stock's container service masked
    # (--runtime) meanwhile: give it back
    if [ "$(systemctl is-enabled waydroid-container.service 2>/dev/null)" = masked-runtime ]; then
        echo "Re-enabling stock Waydroid"
        systemctl unmask --runtime waydroid-container.service
        [ ! -e "$RUNDIR/stock-was-active" ] || systemctl start waydroid-container.service
        rm -f "$RUNDIR/stock-was-active"
    elif [ ! -d /run/systemd/system ] && [ -e "$RUNDIR/stock-was-active" ]; then
        # without systemd the daemon only held its bus name, which went with it
        echo "Restarting stock Waydroid"
        dbus-send --system --type=method_call --dest=org.freedesktop.DBus / \
            org.freedesktop.DBus.StartServiceByName string:id.waydro.Container uint32:0
        rm -f "$RUNDIR/stock-was-active"
    fi
}

# Per-user files, removed as each user (never follow a user's symlinks as root):
# instance launchers would point at a program that is gone, and voice typing's download is of no
# use without it; with $1 = 1 also the cache.
remove_user_files() {
    getent passwd | while IFS=: read -r user _ uid _ _ home _; do
        [ "$uid" -ge 1000 ] 2>/dev/null && [ "$uid" -lt 60000 ] && [ -d "$home" ] || continue
        if [ "$1" = 1 ]; then extra="$home/.cache/palemu"; else extra=""; fi
        runuser -u "$user" -- sh -c '[ ! -d "$1" ] || rm -f "$1"/palemu.*.desktop
                                      ! grep -qx X-Palemu=true "$1"/Waydroid.desktop || rm -f "$1"/Waydroid.desktop
                                      [ -z "$2" ] || rm -rf "$2"
                                      rm -rf "$3"' \
            sh "$home/.local/share/applications" "$extra" "$home/.local/share/palemu/voice" 2>/dev/null
    done
}

remove_files() {
    echo "Removing program files"
    rm -rf "$SV_DIR/palemu"
    rm -f "$PREFIX/lib/systemd/system/palemu.service" /etc/init.d/palemu \
          /usr/share/dbus-1/system.d/com.palemu.Manager.conf \
          /usr/share/dbus-1/system-services/com.palemu.Manager.service \
          /usr/share/applications/com.palemu.Palemu.desktop \
          /usr/share/icons/hicolor/*/apps/palemu.png /usr/share/icons/hicolor/scalable/apps/palemu.svg \
          /usr/lib/udev/rules.d/70-palemu.rules \
          "$PREFIX/bin/palemu" "$PREFIX/bin/palemu-gui" "$PREFIX/bin/palemu-daemon"
    rm -rf "$LIBDIR" "$RUNDIR"
    # the instance names adb uses (only our lines, even if END was deleted)
    sed -i --follow-symlinks '/^# BEGIN palemu /,/^# END palemu$/{/^# BEGIN palemu \|^# END palemu$\|^[0-9a-fA-F.:]\+ palemu-[a-z0-9-]\+$/d}' /etc/hosts 2>/dev/null || true
    if [ -d /run/systemd/system ]; then
        systemctl daemon-reload
        systemctl reload dbus 2>/dev/null || true
    else
        dbus-send --system --type=method_call --dest=org.freedesktop.DBus / org.freedesktop.DBus.ReloadConfig
    fi
}

# rm --one-file-system does not stop at bind mounts of the same filesystem (stock
# Waydroid's data is usually on it): never purge while anything is still mounted
check_unmounted() {
    if [ -n "$(mounts_under "$STATE")" ]; then
        echo "Not uninstalling: still mounted under $STATE:" >&2
        mounts_under "$STATE" >&2
        echo "Reboot, then run this again." >&2
        exit 1
    fi
}

purge_state() {
    rm -rf --one-file-system "$STATE" /etc/palemu
    rm -f "/var/lib/misc/dnsmasq.${PLM_BRIDGE:-plm0}.leases"
    echo "Removed all instances and the image store."
}

if [ "$STOP_ONLY" = 1 ]; then
    stop_all
    remove_user_files 0
    exit 0
fi

if [ "$(cat "$LIBDIR/install-method" 2>/dev/null)" = deb ]; then
    # Installed as a package: the package manager removes it (prerm stops everything,
    # postrm purges the data)
    if [ "$PURGE" = 1 ]; then action=purge; else action=remove; fi
    echo "Removing the palemu package ($action)"
    if command -v apt-get >/dev/null; then
        DEBIAN_FRONTEND=noninteractive apt-get "$action" -y palemu
    elif [ "$PURGE" = 1 ]; then
        dpkg -P palemu
    else
        dpkg -r palemu
    fi
    exit $?
fi

# what setup.sh added (read before a purge deletes the state with the record in it)
SETUP_RECORD=""
[ -f "$STATE/install-record" ] && SETUP_RECORD="$(cat "$STATE/install-record")"
undo_setup() {
    [ -n "$SETUP_RECORD" ] || { echo "No setup record: nothing setup added to undo."; return; }
    echo "Undoing what setup added"
    pkgs=""
    echo "$SETUP_RECORD" | while read -r kind value; do
        case "$kind" in
            repo|key|file)
                case "$value" in
                    /etc/apt/sources.list.d/waydroid.list|/usr/share/keyrings/waydroid.gpg|/etc/modules-load.d/palemu.conf|/etc/apt/preferences.d/palemu-waydroid)
                        rm -f "$value" && echo "  removed $value" ;;
                    *) echo "  left $value (not one setup makes)" ;;
                esac ;;
            service-enabled)
                [ "$value" = waydroid-container ] && systemctl disable --now waydroid-container >/dev/null 2>&1 &&
                    echo "  switched $value back off" ;;
            service-disabled)
                [ "$value" = lxc-net ] && systemctl enable --now lxc-net >/dev/null 2>&1 &&
                    echo "  switched $value back on" ;;
            service-masked)
                [ "$value" = lxc-net ] && systemctl unmask lxc-net >/dev/null 2>&1 &&
                    systemctl start lxc-net >/dev/null 2>&1 && echo "  switched $value back on" ;;
        esac
    done
    pkgs="$(echo "$SETUP_RECORD" | awk '$1 == "package" {printf " %s", $2}')"
    if [ -n "$pkgs" ]; then
        echo "  setup installed these packages; other programs may use them by now, so they stay."
        echo "  To remove them yourself (apt shows what goes before it does anything):"
        if command -v apt-get >/dev/null; then echo "    sudo apt remove$pkgs"
        else echo "    sudo pacman -Rs$pkgs"; fi
    fi
    command -v apt-get >/dev/null && [ ! -f /etc/apt/sources.list.d/waydroid.list ] && apt-get update >/dev/null 2>&1
    return 0
}

if [ "$PURGE" = 1 ] && [ -t 0 ] && [ -z "${PALEMU_YES:-}" ]; then
    # every device's Android: apps, accounts, game progress not saved online
    echo "--purge deletes every Palemu device and all its Android data: apps, accounts and"
    echo "anything not saved online. This can't be undone."
    printf 'Type delete to go on: '
    read -r answer || answer=""
    [ "$answer" = delete ] || { echo "Nothing was removed."; exit 1; }
fi

stop_all
[ "$PURGE" = 1 ] && check_unmounted
remove_files
remove_user_files "$PURGE"
if [ "$PURGE" = 1 ]; then
    purge_state
else
    echo "Instances and images kept in $STATE (use --purge to delete them)."
fi
if [ "$UNDO_SETUP" = 1 ]; then
    undo_setup
elif [ -n "$SETUP_RECORD" ]; then
    echo "What setup added (Waydroid's repository, packages, ...) stays: --undo-setup removes it."
fi
