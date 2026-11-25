#!/bin/sh
# SPDX-License-Identifier: GPL-3.0-or-later
#
# Palemu setup: everything a fresh machine needs, in one go.
#   sh scripts/setup.sh                 as your normal user; asks for your password when needed
#   sh scripts/setup.sh --check         only report what would be done, change nothing
#   sh scripts/setup.sh --yes           don't ask (a kernel is still never installed this way)
#   sh scripts/setup.sh --with-kernel   NVIDIA on Ubuntu: allow installing the newer HWE kernel
#
# Supported: Ubuntu 24.04 (and its flavours), Arch Linux and its derivatives (CachyOS,
# EndeavourOS, Manjaro). GPUs: AMD, Intel and NVIDIA (proprietary driver).
#
# Safe to run again: every step checks first and skips what is already done. Before changing
# anything it checks free space and the package manager's health, shows what it will do and
# asks; it never removes packages. What it adds is written to /var/lib/palemu/install-record,
# which the uninstaller reads to undo it.
set -eu

APP="Palemu"
CMD=palemu
HERE="$(cd "$(dirname "$0")/.." && pwd)"
RECORD=/var/lib/palemu/install-record

# The Waydroid project's apt signing key (repo.waydro.id, kept by Waydroid maintainer Czarek
# Nakamoto; created 2023-08-03, signs the repository's Release files). Checked before apt
# trusts it: Waydroid's own install script takes whatever key the server sends.
WAYDROID_KEY_URL=https://repo.waydro.id/waydroid.gpg
WAYDROID_KEY_FPR=7CE0331F71E0A238BB1002D70E406D181DCEE19C
WAYDROID_LIST=/etc/apt/sources.list.d/waydroid.list
WAYDROID_KEYRING=/usr/share/keyrings/waydroid.gpg
NVIDIA_MIN_KERNEL=6.19              # vkms through configfs (gpu.py)
NEED_GB=12                          # Android's download and images, the store's copy, a device
NEED_GB_IMAGES=6                    # when Android's images are there already
APT="apt-get -o DPkg::Lock::Timeout=600"   # wait for unattended-upgrades instead of failing

YES=0
CHECK=0
WITH_KERNEL=0
for a in "$@"; do
    case "$a" in
        --yes|-y) YES=1 ;;
        --check) CHECK=1 ;;
        --with-kernel) WITH_KERNEL=1 ;;
        -h|--help) sed -n '4,16p' "$0"; exit 0 ;;
        *) echo "unknown option: $a" >&2; exit 2 ;;
    esac
done

if [ -t 1 ]; then B=$(printf '\033[1m'); R=$(printf '\033[31m'); G=$(printf '\033[32m'); Y=$(printf '\033[33m'); N=$(printf '\033[0m')
else B=""; R=""; G=""; Y=""; N=""; fi
STAGE=""
step() { STAGE="$*"; printf '\n%s==> %s%s\n' "$B" "$*" "$N"; }
ok() { printf '    %s✓%s %s\n' "$G" "$N" "$*"; }
note() { printf '    %s!%s %s\n' "$Y" "$N" "$*"; }
die() { printf '\n%sSetup stopped:%s %s\n' "$R" "$N" "$*" >&2; exit 1; }
ask() {     # ask "question" -> 0 for yes (the default)
    [ "$YES" = 1 ] && return 0
    printf '    %s [Y/n] ' "$1"
    read -r reply || reply=n
    case "$reply" in ""|y|Y|yes|Yes) return 0 ;; *) return 1 ;; esac
}
ask_no() {  # ask_no "question" -> 0 only for an explicit yes; --yes never answers it
    [ "$YES" = 1 ] && [ "$WITH_KERNEL" = 0 ] && return 1
    [ "$WITH_KERNEL" = 1 ] && [ "$YES" = 1 ] && return 0
    printf '    %s [y/N] ' "$1"
    read -r reply || reply=n
    case "$reply" in y|Y|yes|Yes) return 0 ;; *) return 1 ;; esac
}
run() {     # run CMD... as root, or show it with --check
    if [ "$CHECK" = 1 ]; then printf '    would run: sudo %s\n' "$*"; return 0; fi
    sudo "$@"
}
record() {  # record KIND VALUE: something setup added, for the uninstaller to undo
    [ "$CHECK" = 1 ] && return 0
    sudo mkdir -p "$(dirname "$RECORD")"
    grep -qxF "$1 $2" "$RECORD" 2>/dev/null || echo "$1 $2" | sudo tee -a "$RECORD" >/dev/null
}
finished=0
on_exit() {
    [ "$finished" = 1 ] && return
    [ "$CHECK" = 1 ] && return
    printf '\n%sSetup didn'"'"'t finish%s (during: %s).\n' "$R" "$N" "${STAGE:-start}" >&2
    printf '    Nothing after that step was changed. Fix what it said above and run it again:\n' >&2
    printf '      sh %s\n' "$0" >&2
}
trap on_exit EXIT

[ "$(id -u)" != 0 ] || die "run this as your normal user, not with sudo: sh $0
    (it asks for your password when it needs it, and sets $APP up for you)"
command -v sudo >/dev/null || die "sudo is needed"

# --- what is this machine (nothing changes here) --------------------------------------------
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
[ "$(uname -m)" = x86_64 ] || die "$APP needs a 64-bit Intel or AMD processor (this is $(uname -m))"

KERNEL="$(uname -r)"
version_at_least() {    # version_at_least HAVE WANT, comparing major.minor
    awk -v have="$1" -v want="$2" 'BEGIN {
        split(have, h, /[.-]/); split(want, w, /[.-]/)
        exit !((h[1] > w[1]) || (h[1] == w[1] && h[2] + 0 >= w[2] + 0)) }'
}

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
    (Ubuntu: Software & Updates > Additional Drivers), restart, then run this again" ;;
    *) note "no GPU driver found ($GPUS): Android will draw on the CPU and games will be slow" ;;
esac
if [ "$NVIDIA" = 1 ] && [ ! -e /dev/nvidiactl ]; then
    die "an NVIDIA card is present but its driver isn't loaded: restart after installing it, then run this again"
fi

case "${XDG_SESSION_TYPE:-}" in
    wayland) ok "desktop session: Wayland" ;;
    x11) note "desktop session: X11. $APP works there through a small Wayland window (Weston),
      but a Wayland session is smoother: pick it at the login screen (the gear icon)" ;;
    *) note "couldn't tell the desktop session type" ;;
esac

# Free space: a full disk can keep the desktop from starting
IMAGES_OK=0
if [ -f /var/lib/waydroid/waydroid.cfg ]; then
    IMG_DIR="$(sed -n 's/^images_path *= *//p' /var/lib/waydroid/waydroid.cfg | head -1)"
    [ -f "${IMG_DIR:-/x}/system.img" ] && [ -f "${IMG_DIR:-/x}/vendor.img" ] && IMAGES_OK=1
fi
need=$NEED_GB
[ "$IMAGES_OK" = 1 ] && need=$NEED_GB_IMAGES
probe=/var/lib
free_kb="$(df -Pk "$probe" | awk 'NR == 2 {print $4}')"
if [ "${free_kb:-0}" -lt $((need * 1024 * 1024)) ]; then
    die "$APP needs about $need GB free on the disk holding $probe; there is $((free_kb / 1024 / 1024)) GB.
    Free some space and run this again"
fi
ok "disk space: $((free_kb / 1024 / 1024)) GB free"

if [ "$FAMILY" = ubuntu ]; then
    [ -z "$(dpkg --audit 2>/dev/null)" ] || die "the package system has unfinished installs: run
      sudo dpkg --configure -a
    then run this again"
    ok "package system healthy"
fi
if [ "$FAMILY" = arch ]; then
    [ ! -e /var/lib/pacman/db.lck ] || die "another package manager is running (or crashed and left its
    lock, /var/lib/pacman/db.lck): let it finish, or restart, then run this again"
    # New packages over an outdated system mix old and new libraries ("partial upgrade"), which
    # Arch doesn't support and which can break programs: the system is brought up to date first
    waiting="$(pacman -Qu 2>/dev/null | wc -l)"
    if [ "$waiting" -gt 0 ]; then
        die "$waiting system updates are waiting. Installing new packages before them can break
    programs on Arch-based systems, so update first, restart, then run this again:
      sudo pacman -Syu"
    fi
    ok "no system updates waiting (as of your last package refresh)"
fi
if [ -f /etc/timeshift/timeshift.json ] || [ -d /etc/snapper/configs ]; then
    note "system snapshots are set up (Timeshift or Snapper): consider excluding /var/lib/waydroid
      and /var/lib/palemu from them (several GB of Android images and data)"
fi
if [ -d "$HOME/.local/share/waydroid/data" ]; then
    note "you already use Waydroid: your apps and data there stay as they are, and $APP shows it
      as device #0. Start it from either $APP or Waydroid, not both at once"
fi

# The packages, and which of them setup adds (the record keeps those)
if [ "$FAMILY" = ubuntu ]; then
    PKGS="waydroid python3-gbinder lxc dnsmasq-base iproute2 iptables openssl curl gnupg
          python3 python3-dbus python3-gi python3-gi-cairo python3-cairo libepoxy0 libgbm1
          gir1.2-gtk-4.0 gir1.2-adw-1 gir1.2-rsvg-2.0 gir1.2-pango-1.0
          adb wl-clipboard weston xclip ffmpeg pulseaudio-utils gir1.2-shumate-1.0"
    have_pkg() { dpkg-query -W -f='${Status}' "$1" 2>/dev/null | grep -q "install ok installed"; }
else
    PKGS="waydroid python-gbinder lxc dnsmasq iproute2 openssl python python-dbus python-gobject
          python-cairo gtk4 libadwaita librsvg pango libepoxy mesa android-tools wl-clipboard weston xclip
          ffmpeg libpulse libshumate"
    command -v iptables >/dev/null || PKGS="$PKGS iptables"
    have_pkg() { pacman -Qq "$1" >/dev/null 2>&1; }
fi
NEW_PKGS=""
for p in $PKGS; do have_pkg "$p" || NEW_PKGS="$NEW_PKGS $p"; done

# --- what will happen -----------------------------------------------------------------------
step "What setup will do"
if [ -n "$NEW_PKGS" ]; then
    echo "    install:$NEW_PKGS"
else
    echo "    install: nothing new (everything is there)"
fi
[ "$FAMILY" = ubuntu ] && [ ! -f "$WAYDROID_LIST" ] && echo "    add the official Waydroid package repository (repo.waydro.id, key checked)"
[ "$IMAGES_OK" = 1 ] || echo "    download Android 13 with Google Play from Waydroid's server (about 1 GB)"
echo "    install $APP and start its service"
echo "    never: remove packages, change your other settings, or touch your files"
if [ "$CHECK" = 0 ] && ! ask "Go ahead?"; then
    finished=1
    echo "    Nothing was changed."
    exit 0
fi

# --- packages -------------------------------------------------------------------------------
step "Installing what $APP needs"
if [ "$FAMILY" = ubuntu ]; then
    if [ ! -f "$WAYDROID_LIST" ]; then
        if [ "$CHECK" = 0 ]; then
            command -v gpg >/dev/null && command -v curl >/dev/null || sudo $APT install -y curl gnupg
            TMPKEY="$(mktemp)"
            curl -fsSL "$WAYDROID_KEY_URL" -o "$TMPKEY" || die "couldn't download Waydroid's signing key"
            FPR="$(gpg --show-keys --with-colons "$TMPKEY" 2>/dev/null | awk -F: '$1 == "fpr" {print $10; exit}')"
            [ "$FPR" = "$WAYDROID_KEY_FPR" ] || { rm -f "$TMPKEY"; die "Waydroid's signing key isn't the expected one
    (got ${FPR:-nothing}, expected $WAYDROID_KEY_FPR): not adding the repository"; }
            sudo install -Dm644 "$TMPKEY" "$WAYDROID_KEYRING"
            rm -f "$TMPKEY"
            echo "deb [signed-by=$WAYDROID_KEYRING] https://repo.waydro.id/ noble main" |
                sudo tee "$WAYDROID_LIST" >/dev/null
            record repo "$WAYDROID_LIST"
            record key "$WAYDROID_KEYRING"
            ok "Waydroid repository added (key $WAYDROID_KEY_FPR checked)"
        else
            printf '    would add https://repo.waydro.id/ noble, key %s\n' "$WAYDROID_KEY_FPR"
        fi
    else
        ok "Waydroid repository already set up"
    fi
    run $APT update
    if [ -n "$NEW_PKGS" ] && [ "$CHECK" = 0 ]; then
        # a dry run first: setup never lets apt remove a package or bring in a kernel
        # shellcheck disable=SC2086
        sim="$($APT -s install $PKGS 2>&1)" || die "apt can't install what $APP needs:
$(echo "$sim" | tail -5)"
        removes="$(echo "$sim" | awk '/^Remv /{print $2}' | tr '\n' ' ')"
        [ -z "$removes" ] || die "installing would remove packages ($removes): stopping without changing anything"
        kernels="$(echo "$sim" | awk '/^Inst linux-image-/{print $2}' | tr '\n' ' ')"
        [ -z "$kernels" ] || die "installing would bring in a kernel ($kernels): stopping without changing anything"
        LXCNET_BEFORE="$(systemctl is-enabled lxc-net 2>/dev/null || true)"
        # shellcheck disable=SC2086
        sudo $APT install -y --no-remove $PKGS
        for p in $NEW_PKGS; do record package "$p"; done
        # Ubuntu's lxc turns on a bridge of its own (lxcbr0, 10.0.3.0/24) that Palemu doesn't use
        # and that can clash with a network: back off, as it was before
        if [ "$LXCNET_BEFORE" != enabled ] && [ "$(systemctl is-enabled lxc-net 2>/dev/null || true)" = enabled ]; then
            sudo systemctl disable --now lxc-net >/dev/null 2>&1 || true
            record service-disabled lxc-net
        fi
    fi
else
    if [ -n "$NEW_PKGS" ]; then
        # --noconfirm answers pacman's own questions with their defaults: a conflict that would
        # remove a package defaults to no, and the install stops with nothing changed
        # shellcheck disable=SC2086
        run pacman -S --needed --noconfirm $PKGS || die "pacman couldn't install what $APP needs (above).
    If it couldn't download them, update first, restart, and run this again:
      sudo pacman -Syu"
        for p in $NEW_PKGS; do record package "$p"; done
    fi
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
    if run $APT install -y --no-remove "linux-modules-extra-$KERNEL"; then
        record package "linux-modules-extra-$KERNEL"
    fi
    run modprobe binder_linux 2>/dev/null && LOADED=1 || true
fi
if binder_ok; then
    ok "Android binder driver"
    # a module we had to load: load it at every boot too (built-in drivers need nothing)
    if [ "$LOADED" = 1 ] && [ ! -f /etc/modules-load.d/palemu.conf ]; then
        if [ "$CHECK" = 1 ]; then echo "    would load binder_linux at boot"
        else
            echo binder_linux | sudo tee /etc/modules-load.d/palemu.conf >/dev/null
            record file /etc/modules-load.d/palemu.conf
        fi
    fi
elif [ "$CHECK" = 0 ]; then
    if [ "$FAMILY" = arch ]; then
        die "this kernel ($KERNEL) has no Android binder driver: install linux-zen (or CachyOS's kernel), restart,
    and run this again"
    fi
    die "this kernel ($KERNEL) has no Android binder driver"
fi

if [ "$NVIDIA" = 1 ] && ! version_at_least "$KERNEL" "$NVIDIA_MIN_KERNEL"; then
    if [ "$FAMILY" = ubuntu ]; then
        note "NVIDIA needs Linux $NVIDIA_MIN_KERNEL or newer for Android's graphics; this is $KERNEL."
        # Ubuntu's HWE kernel, if apt offers one new enough, and the NVIDIA driver for it: without
        # its modules the new kernel would start with no NVIDIA driver (a black or slow screen)
        cand="$(apt-cache policy linux-image-generic-hwe-24.04 2>/dev/null | awk '/Candidate:/{print $2}')"
        extra=""
        driver_ok=0
        if dpkg-query -W -f='${Status}\n' 'nvidia-dkms-*' 2>/dev/null | grep -q "install ok installed"; then
            driver_ok=1     # DKMS builds the driver for every new kernel (the headers come with it)
        else
            ver="$(dpkg-query -W -f='${Package}\n' 'linux-modules-nvidia-*-generic' 2>/dev/null |
                   sed -n 's/^linux-modules-nvidia-\([0-9]*\)-generic$/\1/p' | head -1)"
            if [ -n "$ver" ] && apt-cache show "linux-modules-nvidia-$ver-generic-hwe-24.04" >/dev/null 2>&1; then
                extra="linux-modules-nvidia-$ver-generic-hwe-24.04"
                driver_ok=1
            fi
        fi
        if [ -z "$cand" ] || [ "$cand" = "(none)" ] || ! version_at_least "$cand" "$NVIDIA_MIN_KERNEL"; then
            note "Ubuntu doesn't offer a kernel that new yet: Android will draw on the CPU on this machine"
        elif [ "$driver_ok" = 0 ]; then
            note "couldn't find NVIDIA's driver for Ubuntu's newer kernel, so it isn't installed (the new
      kernel would start without it). Android will draw on the CPU on this machine"
        elif [ "$CHECK" = 1 ]; then
            echo "    would offer: Ubuntu's HWE kernel $cand${extra:+ and $extra} (only with --with-kernel or a yes)"
        elif ask_no "Install Ubuntu's newer kernel ($cand${extra:+, with NVIDIA's driver for it}) and restart afterwards?"; then
            # shellcheck disable=SC2086
            sudo $APT install -y --no-remove linux-generic-hwe-24.04 $extra
            record package linux-generic-hwe-24.04
            [ -n "$extra" ] && record package "$extra"
            REBOOT=1
            note "Your current kernel stays installed. If the screen stays black after the restart:
      restart again, hold Shift (or tap Esc) while the computer starts, pick
      'Advanced options for Ubuntu' and the kernel ending in $KERNEL."
        else
            note "kernel left as it is: Android will draw on the CPU on this machine"
        fi
    else
        note "NVIDIA needs Linux $NVIDIA_MIN_KERNEL or newer; this is $KERNEL: update your kernel for GPU graphics"
    fi
else
    ok "kernel $KERNEL"
fi

# --- Android image --------------------------------------------------------------------------
step "Setting up Android (Waydroid's official Android 13 with Google Play)"
if [ "$IMAGES_OK" = 1 ]; then
    ok "already set up"
elif [ -f /var/lib/waydroid/waydroid.cfg ]; then
    # Waydroid writes its settings before the download: a download that failed leaves them
    note "Waydroid is set up but its Android image is missing (an earlier download didn't finish?).
      Downloading it again resets Waydroid's own settings; apps and data you had in it stay."
    if [ "$CHECK" = 1 ] || ask "Download Android again (about 1 GB)?"; then
        run waydroid init -f -s GAPPS
    else
        die "Android isn't set up: $APP can't run without it"
    fi
else
    note "downloading the Android image from Waydroid's server: about 1 GB, it takes a while"
    run waydroid init -s GAPPS
fi
if [ "$CHECK" = 0 ] && [ "$(systemctl is-enabled waydroid-container 2>/dev/null || true)" != enabled ]; then
    # masked while a Palemu device runs on stock Waydroid's data: leave it then
    if sudo systemctl enable --now waydroid-container >/dev/null 2>&1; then
        record service-enabled waydroid-container
    else
        note "Waydroid's own service wasn't started (a device may be using it): that's fine"
    fi
fi

# --- Palemu ---------------------------------------------------------------------------------
step "Installing $APP"
run sh "$HERE/scripts/install.sh"

if [ "$REBOOT" = 1 ]; then
    step "Almost done"
    note "restart the computer to start the new kernel, then run this again to finish:"
    printf '      sh %s\n' "$0"
    finished=1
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

finished=1
step "Done"
echo "    Open '$APP' from your app grid, or start your device from the terminal:"
echo "      $CMD start 1"
echo "    Each Google account gets its own device: 'Clone' one in the app (it starts signed out)."
echo "    To remove $APP later: sudo /usr/lib/palemu/uninstall.sh (add --purge to remove devices too)"
