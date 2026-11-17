#!/bin/sh
# Install stock Waydroid (Android 13 GAPPS) and waydroid-manager from this checkout.
# Run as: sudo sh dev/bootstrap-host.sh (dev machine only; the real installer comes later)
set -eu
HERE="$(cd "$(dirname "$0")" && pwd)"
[ "$(id -u)" = 0 ] || { echo "run with sudo" >&2; exit 1; }

pacman -S --needed --noconfirm waydroid
[ -f /var/lib/waydroid/waydroid.cfg ] || waydroid init -s GAPPS
systemctl enable --now waydroid-container
sh "$HERE/../scripts/install.sh"
echo "== bootstrap done =="
