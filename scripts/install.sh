#!/bin/sh
# SPDX-License-Identifier: GPL-3.0-or-later
# Install palemu system-wide.
#   sudo scripts/install.sh [--prefix /usr]          install and (re)start the daemon
#   scripts/install.sh --destdir DIR --no-activate    stage the files only (packaging)
# This script is the single source of the installed file layout: the .deb is built
# from its staged output (packaging/deb/build.sh).
set -eu

PREFIX=/usr
DESTDIR=""
ACTIVATE=1
METHOD=script
while [ $# -gt 0 ]; do
    case "$1" in
        --prefix) PREFIX="$2"; shift 2 ;;
        --destdir) DESTDIR="$2"; shift 2 ;;
        --no-activate) ACTIVATE=0; shift ;;
        --method) METHOD="$2"; shift 2 ;;
        -h|--help) sed -n '3,7p' "$0"; exit 0 ;;
        -*) echo "unknown option: $1" >&2; exit 2 ;;
        *) echo "unknown argument: $1" >&2; exit 2 ;;
    esac
done
LIBDIR="$PREFIX/lib/palemu"
BINDIR="$PREFIX/bin"
UNITDIR="$PREFIX/lib/systemd/system"
SRC="$(cd "$(dirname "$0")/.." && pwd)"
D="$DESTDIR"

# What starts the daemon: systemd, OpenRC or runit at boot; any other init, D-Bus on the first
# call. Only one of them may: a D-Bus-started daemon would make the init's own exit and respawn.
if [ -n "$DESTDIR" ]; then
    INIT=package    # a systemd unit, which systemd prefers to the D-Bus Exec others use
elif [ -d /run/systemd/system ]; then
    INIT=systemd
elif [ -d /run/openrc ]; then
    INIT=openrc
elif [ -d /run/runit ]; then
    INIT=runit
else
    INIT=other
fi
case "$INIT" in
    systemd|openrc|runit) DBUS_EXEC=/bin/false ;;
    *) DBUS_EXEC="$BINDIR/palemu-daemon" ;;
esac
if [ -d /etc/runit/sv ]; then
    SV_DIR=/etc/runit/sv; SV_LINKS=/run/runit/service       # Artix
else
    SV_DIR=/etc/sv; SV_LINKS=/var/service                   # Void
fi

if [ -z "$DESTDIR" ]; then
    [ "$(id -u)" = 0 ] || { echo "run as root: sudo $0" >&2; exit 1; }
    command -v waydroid >/dev/null || { echo "stock Waydroid must be installed first" >&2; exit 1; }
    for dep in lxc-start dnsmasq ip openssl; do
        command -v "$dep" >/dev/null || { echo "missing dependency: $dep" >&2; exit 1; }
    done
    python3 -c "import dbus, gi, gbinder" 2>/dev/null || {
        echo "missing Python modules (python3-dbus, python3-gi, python3-gbinder)" >&2; exit 1; }
    if command -v dpkg-query >/dev/null && dpkg-query -S "$LIBDIR" >/dev/null 2>&1; then
        echo "palemu is installed as a package; update it with the .deb, or remove it" >&2
        echo "first (sudo apt remove palemu keeps your instances)." >&2
        exit 1
    fi
fi

# an install from before the rename: its devices move over first (with the old program stopped)
if [ -z "$DESTDIR" ] && { [ -d /usr/lib/waydroid-manager ] || [ -d /var/lib/waydroid-manager ]; }; then
    sh "$SRC/scripts/migrate-from-waydroid-manager.sh" || exit 1
fi

echo "Installing to $D$LIBDIR"
# copied next to the old one and swapped in at the end: a failed copy leaves the old one working
NEWLIB="$D$LIBDIR.new"
rm -rf "$NEWLIB"
mkdir -p "$NEWLIB"
cp -r "$SRC/palemu" "$SRC/data" "$SRC/CHANGELOG.md" "$SRC/NOTICE" "$NEWLIB/"   # the last two: the About dialog
find "$NEWLIB" -name __pycache__ -prune -exec rm -rf {} +
chmod -R u=rwX,go=rX "$NEWLIB"
chmod 755 "$NEWLIB"/data/*.sh
install -m755 "$SRC/scripts/uninstall.sh" "$NEWLIB/uninstall.sh"
install -m755 "$SRC/scripts/migrate-from-waydroid-manager.sh" "$NEWLIB/migrate-from-waydroid-manager.sh"
# libgbinder with the protocols Android 15+ need (packaging/build-libgbinder.sh); without
# it, the system's is used and those versions can't install apps or share the clipboard
if [ -f "$SRC/build/lib/libgbinder.so.1" ]; then
    install -Dm644 "$SRC/build/lib/libgbinder.so.1" "$NEWLIB/lib/libgbinder.so.1"
    install -Dm644 "$SRC/build/lib/libgbinder.LICENSE" "$NEWLIB/lib/libgbinder.LICENSE"
fi
echo "$METHOD" > "$NEWLIB/install-method"
rm -rf "$D$LIBDIR.old"
[ -d "$D$LIBDIR" ] && mv "$D$LIBDIR" "$D$LIBDIR.old"
mv "$NEWLIB" "$D$LIBDIR"
rm -rf "$D$LIBDIR.old"

mkdir -p "$D$BINDIR"
for tool in palemu:palemu palemu-gui:"palemu gui" \
            palemu-daemon:palemu.daemon.main; do
    name="${tool%%:*}"
    module="${tool#*:}"
    # D-Bus starts the daemon with an empty environment (no init does it): without PATH,
    # Python has no sys.executable to start its helpers with
    cat > "$D$BINDIR/$name" <<EOF
#!/bin/sh
export PATH="\${PATH:-/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin}"
PYTHONPATH="$LIBDIR\${PYTHONPATH:+:\$PYTHONPATH}" exec python3 -P -m $module "\$@"
EOF
    chmod 755 "$D$BINDIR/$name"
done

install -Dm644 "$SRC/data/dbus/com.palemu.Manager.conf" \
    "$D/usr/share/dbus-1/system.d/com.palemu.Manager.conf"
mkdir -p "$D/usr/share/dbus-1/system-services"
sed "s|@DBUS_EXEC@|$DBUS_EXEC|" "$SRC/data/dbus/system-services/com.palemu.Manager.service" \
    > "$D/usr/share/dbus-1/system-services/com.palemu.Manager.service"
chmod 644 "$D/usr/share/dbus-1/system-services/com.palemu.Manager.service"
mkdir -p "$D$UNITDIR"
sed "s|@BINDIR@|$BINDIR|g" "$SRC/data/systemd/palemu.service" > "$D$UNITDIR/palemu.service"
chmod 644 "$D$UNITDIR/palemu.service"
if [ "$INIT" = openrc ]; then
    sed "s|@BINDIR@|$BINDIR|g" "$SRC/data/openrc/palemu" > /etc/init.d/palemu
    chmod 755 /etc/init.d/palemu
elif [ "$INIT" = runit ]; then
    mkdir -p "$SV_DIR/palemu"
    sed "s|@BINDIR@|$BINDIR|g" "$SRC/data/runit/palemu/run" > "$SV_DIR/palemu/run"
    chmod 755 "$SV_DIR/palemu/run"
fi
install -Dm644 "$SRC/data/udev/70-palemu.rules" "$D/usr/lib/udev/rules.d/70-palemu.rules"
install -Dm644 "$SRC/data/applications/com.palemu.Palemu.desktop" \
    "$D/usr/share/applications/com.palemu.Palemu.desktop"
# the icon, at each size the theme has (branding/make-icons.py draws them)
for icon in $(cd "$SRC/data/icons" && find hicolor -name 'palemu.*'); do
    install -Dm644 "$SRC/data/icons/$icon" "$D/usr/share/icons/$icon"
done
if [ -z "$DESTDIR" ] && command -v gtk-update-icon-cache >/dev/null; then
    gtk-update-icon-cache -qtf /usr/share/icons/hicolor 2>/dev/null || true
fi
# a configuration file: never overwrite the user's copy
if [ -n "$DESTDIR" ] || [ ! -f /etc/palemu/daemon.conf ]; then
    install -Dm644 "$SRC/data/daemon.conf" "$D/etc/palemu/daemon.conf"
fi

[ "$ACTIVATE" = 1 ] || exit 0

# (re)start: a restarted daemon adopts running instances
if [ "$INIT" = systemd ]; then
    systemctl daemon-reload
    systemctl reload dbus 2>/dev/null || true
    systemctl enable palemu.service
    systemctl restart palemu.service
else
    dbus-send --system --type=method_call --dest=org.freedesktop.DBus / org.freedesktop.DBus.ReloadConfig
    case "$INIT" in
        openrc)
            rc-update add palemu default >/dev/null
            rc-service palemu restart ;;
        runit)
            if [ -e "$SV_LINKS/palemu" ]; then
                sv restart "$SV_LINKS/palemu"
            else
                ln -s "$SV_DIR/palemu" "$SV_LINKS/"      # runsvdir starts it within 5 s
            fi ;;
        *)
            # D-Bus starts the new one; the old one stops on SIGTERM
            if pkill -f -- '-m palemu\.daemon\.main'; then
                for _ in 1 2 3 4 5 6 7 8 9 10; do
                    pgrep -f -- '-m palemu\.daemon\.main' >/dev/null || break
                    sleep 1
                done
            fi
            dbus-send --system --type=method_call --print-reply=literal --dest=org.freedesktop.DBus / \
                org.freedesktop.DBus.StartServiceByName string:com.palemu.Manager uint32:0 \
                >/dev/null ;;
    esac
    # OpenRC and runit return before it's on the bus (systemd's Type=dbus waits): don't let the
    # first command after this fail
    for _ in $(seq 1 20); do
        dbus-send --system --print-reply --dest=org.freedesktop.DBus / org.freedesktop.DBus.NameHasOwner \
            string:com.palemu.Manager 2>/dev/null | grep -q true && break
        sleep 0.5
    done
fi
echo "Done. Open 'Palemu' from your app grid, or:"
echo "  palemu create --name \"Account 1\"    # create an instance (prints its number)"
echo "  palemu start 1                       # start it and open its window"
echo "Uninstall later with: sudo $LIBDIR/uninstall.sh [--purge]"
