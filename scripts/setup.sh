#!/bin/sh
# SPDX-License-Identifier: GPL-3.0-or-later
#
# Palemu setup: everything a fresh machine needs, in one go.
#   sh scripts/setup.sh            as your normal user; asks for your password when it needs it
#   sh scripts/setup.sh --yes      no questions (accept the defaults)
#   sh scripts/setup.sh --check    only report what would be done
#
# Supported: Ubuntu 24.04 (and its flavours), Arch Linux and its derivatives (CachyOS,
# EndeavourOS, Manjaro). GPUs: AMD, Intel and NVIDIA (proprietary driver).
#
# Safe to run again: every step checks first and skips what is already done.
set -eu

APP="Palemu"
CMD=waydroid-manager                 # the installed command (renamed with the rebrand)
HERE="$(cd "$(dirname "$0")/.." && pwd)"

# The Waydroid project's apt signing key (repo.waydro.id, kept by Waydroid maintainer Czarek
# Nakamoto; created 2023-08-03, signs the repository's Release files). Checked before apt
# trusts it: Waydroid's own install script takes whatever key the server sends.
WAYDROID_KEY_URL=https://repo.waydro.id/waydroid.gpg
WAYDROID_KEY_FPR=7CE0331F71E0A238BB1002D70E406D181DCEE19C
NVIDIA_MIN_KERNEL=6.19              # vkms through configfs (gpu.py)

YES=0
CHECK=0
for a in "$@"; do
    case "$a" in
        --yes|-y) YES=1 ;;
        --check) CHECK=1 ;;
        -h|--help) sed -n '4,12p' "$0"; exit 0 ;;
        *) echo "unknown option: $a" >&2; exit 2 ;;
    esac
done

if [ -t 1 ]; then B=$(printf '\033[1m'); R=$(printf '\033[31m'); G=$(printf '\033[32m'); Y=$(printf '\033[33m'); N=$(printf '\033[0m')
else B=""; R=""; G=""; Y=""; N=""; fi
step() { printf '\n%s==> %s%s\n' "$B" "$*" "$N"; }
ok() { printf '    %s✓%s %s\n' "$G" "$N" "$*"; }
note() { printf '    %s!%s %s\n' "$Y" "$N" "$*"; }
die() { printf '\n%sSetup stopped:%s %s\n' "$R" "$N" "$*" >&2; exit 1; }
ask() {     # ask "question" -> 0 for yes (the default)
    [ "$YES" = 1 ] && return 0
    printf '    %s [Y/n] ' "$1"
    read -r reply || reply=n
    case "$reply" in ""|y|Y|yes|Yes) return 0 ;; *) return 1 ;; esac
}
run() {     # run CMD... as root, or show it with --check
    if [ "$CHECK" = 1 ]; then printf '    would run: sudo %s\n' "$*"; return 0; fi
    sudo "$@"
}

[ "$(id -u)" != 0 ] || die "run this as your normal user, not with sudo: sh $0
    (it asks for your password when it needs it, and sets $APP up for you)"
command -v sudo >/dev/null || die "sudo is needed"
USER_NAME="$(id -un)"

# --- what is this machine ------------------------------------------------------------------
step "Checking this computer"
[ -r /etc/os-release ] || die "can't tell which Linux this is (no /etc/os-release)"
. /etc/os-release
case " ${ID:-} ${ID_LIKE:-} " in
    *" ubuntu "*) FAMILY=ubuntu ;;
    *" arch "*) FAMILY=arch ;;
    *) die "${PRETTY_NAME:-this system} isn't supported yet (Ubuntu 24.04 or Arch/CachyOS)" ;;
esac
if [ "$FAMILY" = ubuntu ]; then
    CODENAME="${UBUNTU_CODENAME:-${VERSION_CODENAME:-}}"
    [ "$CODENAME" = noble ] || die "${PRETTY_NAME:-this Ubuntu} isn't supported yet: $APP needs Ubuntu 24.04"
fi
ok "${PRETTY_NAME:-$ID}"

KERNEL="$(uname -r)"
kernel_at_least() {     # kernel_at_least 6.19
    awk -v have="$KERNEL" -v want="$1" 'BEGIN {
        split(have, h, /[.-]/); split(want, w, /[.-]/)
        exit !((h[1] > w[1]) || (h[1] == w[1] && h[2] + 0 >= w[2] + 0)) }'
}

# GPUs by kernel driver
GPUS=""
for d in /sys/class/drm/card[0-9]*/device/driver; do
    [ -e "$d" ] || continue
    GPUS="$GPUS $(basename "$(readlink -f "$d")")"
done
NVIDIA=0
case "$GPUS" in *nvidia*) NVIDIA=1 ;; esac
case "$GPUS" in
    *amdgpu*|*i915*|*xe*) ok "graphics:$GPUS" ;;
    *nvidia*) ok "graphics: NVIDIA (proprietary driver)" ;;
    *nouveau*) die "this NVIDIA card runs the open nouveau driver: install NVIDIA's own driver first
    (Ubuntu: Software & Updates > Additional Drivers), reboot, then run this again" ;;
    *) note "no GPU driver found ($GPUS): Android will draw on the CPU and games will be slow" ;;
esac
if [ "$NVIDIA" = 1 ] && [ ! -e /dev/nvidiactl ]; then
    die "an NVIDIA card is present but its driver isn't loaded: reboot after installing it, then run this again"
fi

case "${XDG_SESSION_TYPE:-}" in
    wayland) ok "desktop session: Wayland" ;;
    x11) note "desktop session: X11. $APP works there through a small Wayland window (Weston),
      but a Wayland session is smoother: pick it at the login screen (the gear icon)" ;;
    *) note "couldn't tell the desktop session type" ;;
esac

# --- packages ------------------------------------------------------------------------------
step "Installing what $APP needs"
if [ "$FAMILY" = ubuntu ]; then
    PKGS="waydroid python3-gbinder lxc dnsmasq-base iproute2 iptables openssl curl gnupg
          python3 python3-dbus python3-gi python3-gi-cairo python3-cairo libepoxy0 libgbm1
          gir1.2-gtk-4.0 gir1.2-adw-1 gir1.2-rsvg-2.0 gir1.2-pango-1.0
          adb wl-clipboard weston xclip"
    if [ ! -f /etc/apt/sources.list.d/waydroid.list ]; then
        note "adding the official Waydroid package repository (repo.waydro.id)"
        if [ "$CHECK" = 0 ]; then
            command -v gpg >/dev/null && command -v curl >/dev/null || sudo apt-get install -y curl gnupg
            TMPKEY="$(mktemp)"
            trap 'rm -f "$TMPKEY"' EXIT
            curl -fsSL "$WAYDROID_KEY_URL" -o "$TMPKEY" || die "couldn't download Waydroid's signing key"
            FPR="$(gpg --show-keys --with-colons "$TMPKEY" 2>/dev/null | awk -F: '$1 == "fpr" {print $10; exit}')"
            [ "$FPR" = "$WAYDROID_KEY_FPR" ] || die "Waydroid's signing key isn't the expected one
    (got ${FPR:-nothing}, expected $WAYDROID_KEY_FPR): not adding the repository"
            sudo install -Dm644 "$TMPKEY" /usr/share/keyrings/waydroid.gpg
            echo "deb [signed-by=/usr/share/keyrings/waydroid.gpg] https://repo.waydro.id/ noble main" |
                sudo tee /etc/apt/sources.list.d/waydroid.list >/dev/null
            ok "Waydroid repository added (key $WAYDROID_KEY_FPR checked)"
        else
            printf '    would add https://repo.waydro.id/ noble, key %s\n' "$WAYDROID_KEY_FPR"
        fi
    else
        ok "Waydroid repository already set up"
    fi
    run apt-get update
    # shellcheck disable=SC2086
    run apt-get install -y $PKGS
else
    PKGS="waydroid python-gbinder lxc dnsmasq iproute2 openssl python python-dbus python-gobject
          python-cairo gtk4 libadwaita librsvg pango libepoxy mesa android-tools wl-clipboard weston xclip"
    # a firewall backend: keep whichever is there (iptables-nft on CachyOS)
    command -v iptables >/dev/null || PKGS="$PKGS iptables"
    # shellcheck disable=SC2086
    run pacman -S --needed --noconfirm $PKGS
fi
[ "$CHECK" = 1 ] || ok "packages installed"

# --- kernel ---------------------------------------------------------------------------------
step "Checking the kernel"
REBOOT=0
binder_ok() { grep -q binder /proc/filesystems 2>/dev/null || [ -e /dev/binderfs/binder-control ]; }
LOADED=0
if ! binder_ok; then
    run modprobe binder_linux 2>/dev/null && LOADED=1 || true
fi
if ! binder_ok && [ "$FAMILY" = ubuntu ]; then
    note "the Android binder driver is in Ubuntu's extra kernel modules: installing them"
    run apt-get install -y "linux-modules-extra-$KERNEL" || true
    run modprobe binder_linux 2>/dev/null && LOADED=1 || true
fi
if binder_ok; then
    ok "Android binder driver"
    # a module we had to load: load it at every boot too (built-in drivers need nothing)
    if [ "$LOADED" = 1 ] && [ ! -f /etc/modules-load.d/palemu.conf ]; then
        if [ "$CHECK" = 1 ]; then echo "    would load binder_linux at boot"
        else echo binder_linux | sudo tee /etc/modules-load.d/palemu.conf >/dev/null; fi
    fi
elif [ "$CHECK" = 0 ]; then
    if [ "$FAMILY" = arch ]; then
        die "this kernel ($KERNEL) has no Android binder driver: install linux-zen (or CachyOS's kernel), reboot,
    and run this again"
    fi
    die "this kernel ($KERNEL) has no Android binder driver"
fi

if [ "$NVIDIA" = 1 ] && ! kernel_at_least "$NVIDIA_MIN_KERNEL"; then
    if [ "$FAMILY" = ubuntu ]; then
        note "NVIDIA needs Linux $NVIDIA_MIN_KERNEL or newer; this is $KERNEL. Ubuntu's HWE kernel is newer."
        if ask "Install Ubuntu's HWE kernel (a restart is needed afterwards)?"; then
            run apt-get install -y linux-generic-hwe-24.04
            REBOOT=1
        else
            note "without it, Android draws on the CPU on this machine"
        fi
    else
        note "NVIDIA needs Linux $NVIDIA_MIN_KERNEL or newer; this is $KERNEL: update your kernel"
    fi
else
    ok "kernel $KERNEL"
fi

# --- Android image --------------------------------------------------------------------------
step "Setting up Android (Waydroid's official Android 13 with Google Play)"
if [ -f /var/lib/waydroid/waydroid.cfg ]; then
    ok "already set up"
else
    note "downloading the Android image from Waydroid's server: about 1 GB, it takes a while"
    run waydroid init -s GAPPS
fi
run systemctl enable --now waydroid-container

# --- Palemu ---------------------------------------------------------------------------------
step "Installing $APP"
run sh "$HERE/scripts/install.sh"

if [ "$REBOOT" = 1 ]; then
    step "Almost done"
    note "restart the computer to start the new kernel, then run this again to finish:"
    printf '      sh %s\n' "$0"
    exit 0
fi

# --- the first device -----------------------------------------------------------------------
step "Your first Android device"
if [ "$CHECK" = 1 ]; then
    echo "    would create 'Account 1' (portrait 720x1600, Pixel 7) if you have none"
elif "$CMD" list 2>/dev/null | awk 'NR > 1 && $1 != "0"' | grep -q .; then
    ok "you already have one"
elif ask "Create one now (portrait, for phone games)?"; then
    "$CMD" create --name "Account 1" --width 720 --height 1600 --dpi 320 --device pixel_7 >/dev/null
    ok "created 'Account 1'"
fi

step "Done"
echo "    Open '$APP' from your app grid, or start your device from the terminal:"
echo "      $CMD start 1"
echo "    Each Google account gets its own device: 'Clone' one in the app (it starts signed out)."
