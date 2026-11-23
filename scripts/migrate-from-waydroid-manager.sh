#!/bin/sh
# SPDX-License-Identifier: GPL-3.0-or-later
#
# Move an install from before the rename (waydroid-manager) over to Palemu: devices, their
# Android data, settings, images and desktop entries carry over; the old program is removed.
# Run as root by install.sh and the package's postinst; does nothing when there is nothing to move.
set -u

OLD_LIB=/usr/lib/waydroid-manager
OLD_STATE=/var/lib/waydroid-manager
OLD_ETC=/etc/waydroid-manager
NEW_STATE=/var/lib/palemu
NEW_ETC=/etc/palemu

[ "$(id -u)" = 0 ] || { echo "run as root" >&2; exit 1; }
[ -d "$OLD_LIB" ] || [ -d "$OLD_STATE" ] || exit 0
echo "Moving waydroid-manager's devices over to Palemu"

# 1. The old program stops its devices and its network, with its own scripts
if [ -x /usr/bin/waydroid-manager ]; then
    timeout 120 /usr/bin/waydroid-manager stop --all >/dev/null 2>&1 || true
fi
if [ -d /run/systemd/system ]; then
    systemctl disable --now waydroid-manager.service >/dev/null 2>&1 || true
    systemctl stop waydroid-manager-dnsmasq.service >/dev/null 2>&1 || true
    for u in $(systemctl list-units --all --plain --no-legend 'waydroid-manager-session-*' 2>/dev/null | awk '{print $1}'); do
        systemctl stop "$u" >/dev/null 2>&1 || true
    done
fi
pkill -f -- '-m waydroid_manager' 2>/dev/null || true
if [ -x "$OLD_LIB/data/waydroid-manager-net.sh" ]; then
    # shellcheck disable=SC1091
    ( [ -f /run/waydroid-manager/net.env ] && set -a && . /run/waydroid-manager/net.env && set +a
      sh "$OLD_LIB/data/waydroid-manager-net.sh" teardown force ) >/dev/null 2>&1 || true
fi
for c in $(lxc-ls -P "$OLD_STATE/lxc" --active 2>/dev/null); do
    lxc-stop -P "$OLD_STATE/lxc" -n "$c" -k >/dev/null 2>&1 || true
done

# 2. Nothing may stay mounted under the old tree (data guards, #0's stock data, rootfs)
if [ -d "$OLD_STATE" ]; then
    awk -v d="$OLD_STATE" '$2 == d || index($2, d "/") == 1 {print $2}' /proc/self/mounts | sort -r |
    while read -r m; do umount -l "$m" 2>/dev/null || true; done
    if awk -v d="$OLD_STATE" '$2 == d || index($2, d "/") == 1 {f=1} END {exit !f}' /proc/self/mounts; then
        echo "  something is still mounted under $OLD_STATE: reboot and run the installer again" >&2
        exit 1
    fi
fi

# 3. The state and settings move; paths and names inside them follow
if [ -d "$OLD_STATE" ] && [ ! -e "$NEW_STATE" ]; then
    mv "$OLD_STATE" "$NEW_STATE"
    for d in "$NEW_STATE"/lxc/wdm-*; do
        [ -d "$d" ] || continue
        new="$NEW_STATE/lxc/plm-${d##*/wdm-}"
        mv "$d" "$new"
        # generated at every start, and full of the old paths: lxc can't read them where they are
        rm -f "$new/config" "$new/config_nodes" "$new/config_session" "$new/waydroid.seccomp"
        rm -rf "$new/dev"
    done
    find "$NEW_STATE" -maxdepth 3 \( -name 'instance.cfg' -o -name 'image.cfg' \) -type f |
    while read -r f; do
        sed -i -e "s|$OLD_STATE|$NEW_STATE|g" -e 's|binderfs/wdm\([0-9]*\)-|binderfs/plm\1-|g' \
            -e 's|= wdm\([0-9]*\)-\(binder\|vndbinder\|hwbinder\)|= plm\1-\2|g' "$f"
    done
    echo "  devices moved to $NEW_STATE"
elif [ -d "$OLD_STATE" ]; then
    echo "  both $OLD_STATE and $NEW_STATE exist: leaving $OLD_STATE as it is" >&2
fi
if [ -d "$OLD_ETC" ] && [ ! -e "$NEW_ETC" ]; then
    mv "$OLD_ETC" "$NEW_ETC"
    sed -i -e 's/^bridge = wdm0$/bridge = plm0/' -e 's/waydroid-manager/palemu/g' "$NEW_ETC/daemon.conf" 2>/dev/null || true
fi

# 4. The old program's files go (its devices are Palemu's now)
sed -i --follow-symlinks '/^# BEGIN waydroid-manager /,/^# END waydroid-manager$/d' /etc/hosts 2>/dev/null || true
rm -rf "$OLD_LIB" /run/waydroid-manager
rm -f /usr/bin/waydroid-manager /usr/bin/waydroid-manager-gui /usr/bin/waydroid-manager-daemon \
      /usr/lib/systemd/system/waydroid-manager.service /etc/systemd/system/waydroid-manager.service \
      /usr/share/dbus-1/system.d/io.github.waydroidmanager.Manager.conf \
      /usr/share/dbus-1/system-services/io.github.waydroidmanager.Manager.service \
      /usr/lib/udev/rules.d/70-waydroid-manager.rules \
      /usr/share/applications/io.github.waydroidmanager.desktop \
      /etc/init.d/waydroid-manager /var/lib/misc/dnsmasq.wdm0.leases /var/log/waydroid-manager.log
rm -rf /etc/sv/waydroid-manager /etc/runit/sv/waydroid-manager

# 5. Each user's desktop entries, launchers and caches follow the new name
getent passwd | while IFS=: read -r user _ uid _ _ home _; do
    [ "$uid" -ge 1000 ] 2>/dev/null && [ "$uid" -lt 60000 ] && [ -d "$home" ] || continue
    runuser -u "$user" -- sh -c '
        apps="$1/.local/share/applications"
        for f in "$apps"/waydroid-manager.*.desktop; do
            [ -f "$f" ] || continue
            new="$apps/palemu.${f##*/waydroid-manager.}"
            sed -e "s/waydroid-manager/palemu/g" -e "s/X-WaydroidManager/X-Palemu/g" "$f" > "$new" && rm -f "$f"
        done
        if [ -f "$apps/Waydroid.desktop" ] && grep -qx "X-WaydroidManager=true" "$apps/Waydroid.desktop"; then
            sed -i -e "s/waydroid-manager/palemu/g" -e "s/X-WaydroidManager/X-Palemu/g" "$apps/Waydroid.desktop"
        fi
        for base in "$1/.cache" "$1/.local/share"; do
            [ -d "$base/waydroid-manager" ] && [ ! -e "$base/palemu" ] && mv "$base/waydroid-manager" "$base/palemu"
        done
        command -v update-desktop-database >/dev/null && update-desktop-database "$apps" 2>/dev/null
        exit 0' sh "$home" 2>/dev/null || true
done
if [ -d /run/systemd/system ]; then
    systemctl daemon-reload
    systemctl reload dbus >/dev/null 2>&1 || true
fi
echo "  done: your devices are in Palemu now"
