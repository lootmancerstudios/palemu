#!/bin/sh
# Collect boot diagnostics for one instance into ~/waydock-diag-<id>.txt
# Run as: sudo sh dev/diag.sh <id>
set -eu
ID="${1:?usage: sudo sh dev/diag.sh <instance-number>}"
case "$ID" in *[!0-9]*) echo "instance id must be a number" >&2; exit 2 ;; esac
[ "$(id -u)" = 0 ] || { echo "run with sudo" >&2; exit 1; }
OWNER="${SUDO_USER:-root}"
USER_HOME="$(getent passwd "$OWNER" | cut -d: -f6)"
OUT="$USER_HOME/waydock-diag-$ID.txt"

# Collect into a root-owned temp file, then write $OUT as the user, so a symlink
# planted there can only reach files the user could already write.
TMP="$(mktemp)"
trap 'rm -f "$TMP"' EXIT
{
    echo "== getprop =="
    waydroid-manager shell "$ID" getprop 2>&1 |
        grep -E 'boot|init.svc|fingerprint|security_patch|native.bridge|product.model' || true
    echo "== logcat (errors and warnings) =="
    waydroid-manager logcat "$ID" -d -b all '*:W' 2>&1 | tail -400
    echo "== dmesg =="
    dmesg 2>&1 | grep -iE 'binder|apex|loop|denied|wdm|waydroid|lxc' | tail -80 || true
} > "$TMP" 2>&1

runuser -u "$OWNER" -- sh -c 'umask 077; cat > "$1"' sh "$OUT" < "$TMP"
echo "wrote $OUT"
