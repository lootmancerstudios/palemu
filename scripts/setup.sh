#!/bin/sh
# SPDX-License-Identifier: GPL-3.0-or-later
#
# Palemu setup: everything a fresh machine needs, in one go.
#   sh scripts/setup.sh                 as your normal user; asks for your password when needed
#   sh scripts/setup.sh --check         only report: what this computer has, what installing would do,
#                                       and whether it should work. Changes nothing
#   sh scripts/setup.sh --yes           don't ask
#   sh scripts/setup.sh --with-kernel   NVIDIA on Ubuntu: also install Ubuntu's newer (HWE) kernel
#                                       beside yours. Without this the kernel is never touched
#   sh scripts/setup.sh --verbose       show what the package manager prints (it goes to a log)
#   sh scripts/setup.sh --no-test       don't start a device at the end to see that Android runs
#   sh scripts/setup.sh --update        updating Palemu (its Update button, `palemu update`): leave
#                                       the devices alone, neither creating nor starting one
#
# Supported: Ubuntu 24.04, 25.10 and 26.04 (and their flavours), Arch Linux and its derivatives
# (CachyOS, EndeavourOS, Manjaro). GPUs: AMD, Intel and NVIDIA (proprietary driver).
#
# Safe to run again: every step checks first and skips what is already done. Before changing
# anything it checks free space and the package manager's health, shows what it will do and
# asks. It never removes a package, and never installs or changes a kernel, a graphics driver or
# the boot loader (but the kernel --with-kernel asks for). What it adds is written to
# /var/lib/palemu/install-record, which the uninstaller reads to undo it. What the package manager
# and the installer print goes to ~/.cache/palemu/setup.log; at the end setup starts the first
# device and says whether Android runs on this computer (exit status 3 if it doesn't).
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
# apt takes only Waydroid's own packages from that repository, whatever else it may come to hold
WAYDROID_PIN=/etc/apt/preferences.d/palemu-waydroid
WAYDROID_NAMES="waydroid waydroid-sensors python3-gbinder libgbinder libgbinder-tools libglibutil"
# What decides whether the computer starts and shows a picture: kernels, NVIDIA's driver, drivers
# built on this computer (DKMS), firmware and the boot loader. apt may not install or change one
# of these as a side effect of installing what Palemu needs
GUARDED='^(linux-(image|headers|modules|generic|signed|firmware|oem|lowlatency)|nvidia-|libnvidia-|xserver-xorg-video-nvidia|dkms$|.*-dkms$|grub|shim|intel-microcode|amd64-microcode)'
# The graphics drivers' other half: Mesa (AMD, Intel), libdrm, the video decoding drivers and the
# X server. A new package may come in, but one that is installed is never updated on the side
GRAPHICS='^(mesa-|libgl1-mesa|libglx-mesa|libegl-mesa|libglapi-mesa|libgbm|libgallium|libosmesa|libxatracker|libdrm|libva|libvdpau|libvulkan|libllvm|va-driver|vdpau-driver|i965-va|intel-media-va|xserver-xorg|xwayland)'
BOOT_NEED_MB=500                    # a second kernel and its initramfs in /boot
NVIDIA_MIN_KERNEL=6.19              # vkms through configfs (gpu.py)
NEED_GB=12                          # Android's download and images, the store's copy, a device
NEED_GB_IMAGES=6                    # when Android's images are there already
NEED_GB_UPDATE=1                    # for updating Palemu alone
# wait for unattended-upgrades instead of failing; a changed config file keeps the user's version
# without a question (asked where "quiet" hides it, it would look like a hang)
APT="apt-get -o DPkg::Lock::Timeout=600 -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold"

YES=0
CHECK=0
WITH_KERNEL=0
VERBOSE=0
TEST=1
UPDATE=0
for a in "$@"; do
    case "$a" in
        --yes|-y) YES=1 ;;
        --check) CHECK=1 ;;
        --with-kernel) WITH_KERNEL=1 ;;
        --verbose) VERBOSE=1 ;;
        --no-test) TEST=0 ;;
        --update) UPDATE=1; TEST=0 ;;
        -h|--help) sed -n '4,24p' "$0"; exit 0 ;;
        *) echo "unknown option: $a" >&2; exit 2 ;;
    esac
done

if [ -t 1 ]; then B=$(printf '\033[1m'); R=$(printf '\033[31m'); G=$(printf '\033[32m'); Y=$(printf '\033[33m'); N=$(printf '\033[0m')
else B=""; R=""; G=""; Y=""; N=""; fi
STAGE=""
HEADING=""      # --check: a stage's heading, printed with the first thing it has to say
NOTES=0         # --check: how many things worth knowing were said (the lines marked !)
step() {    # step TITLE [TITLE FOR --check]: a check reports, and its headings say so
    STAGE="$1"
    if [ "$CHECK" = 1 ]; then HEADING="${2:-$1}"; return 0; fi
    printf '\n%s==> %s%s\n' "$B" "$1" "$N"
}
heading() {
    [ -n "$HEADING" ] || return 0
    printf '\n%s==> %s%s\n' "$B" "$HEADING" "$N"
    HEADING=""
}
ok() { heading; printf '    %s✓%s %s\n' "$G" "$N" "$*"; }
note() { heading; NOTES=$((NOTES + 1)); printf '    %s!%s %s\n' "$Y" "$N" "$*"; }
would() {   # --check: a step setup would take. The summary names them; each one only with --verbose
    [ "$VERBOSE" = 1 ] || return 0
    heading
    printf '    would %s\n' "$*"
}
die() {
    if [ "$CHECK" = 1 ]; then
        printf '\n%s==> Result%s\n    %s✗ Not ready:%s %s\n\n    Nothing was changed.\n' "$B" "$N" "$R" "$N" "$*" >&2
        exit 1
    fi
    printf '\n%sSetup stopped:%s %s\n' "$R" "$N" "$*" >&2
    exit 1
}
ask() {     # ask "question" -> 0 for yes (the default)
    [ "$YES" = 1 ] && return 0
    printf '    %s [Y/n] ' "$1"
    read -r reply || reply=n
    case "$reply" in ""|y|Y|yes|Yes) return 0 ;; *) return 1 ;; esac
}
ask_no() {  # ask_no "question" -> 0 only for an explicit yes (--yes with --with-kernel is one)
    [ "$WITH_KERNEL" = 1 ] || return 1
    [ "$YES" = 1 ] && return 0
    printf '    %s [y/N] ' "$1"
    read -r reply || reply=n
    case "$reply" in y|Y|yes|Yes) return 0 ;; *) return 1 ;; esac
}
run() {     # run CMD... as root, or show it with --check
    if [ "$CHECK" = 1 ]; then would "run: sudo $*"; return 0; fi
    sudo "$@"
}
LOG="${XDG_CACHE_HOME:-$HOME/.cache}/palemu/setup.log"
quiet() {   # quiet "what it does" CMD...: CMD as root, with what it prints in the log and a dot every
            # few seconds here; if it fails, the log's last lines are shown
    what="$1"
    shift
    if [ "$CHECK" = 1 ]; then would "run: sudo $*"; return 0; fi
    if [ "$VERBOSE" = 1 ]; then sudo "$@"; return; fi
    printf '    %s: ' "$what"
    { echo; echo "=== $what: sudo $*"; } >> "$LOG"
    dots=""
    if [ -t 1 ]; then
        ( while sleep 3; do printf '.'; done ) &
        dots=$!
    fi
    rc=0
    sudo "$@" >> "$LOG" 2>&1 || rc=$?
    if [ -n "$dots" ]; then kill "$dots" 2>/dev/null; wait "$dots" 2>/dev/null || true; fi
    [ -z "$dots" ] || printf ' '
    if [ "$rc" = 0 ]; then printf 'done\n'; return 0; fi
    printf '%sfailed%s\n' "$R" "$N"
    tail -n 12 "$LOG" | sed 's/^/      /'
    printf '    Everything it printed is in %s\n' "$LOG"
    return "$rc"
}
# apt may not stop to ask a question nobody can see
APT_ENV="env DEBIAN_FRONTEND=noninteractive NEEDRESTART_SUSPEND=1"
record() {  # record KIND VALUE: something setup added, for the uninstaller to undo
    [ "$CHECK" = 1 ] && return 0
    sudo mkdir -p "$(dirname "$RECORD")"
    grep -qxF "$1 $2" "$RECORD" 2>/dev/null || echo "$1 $2" | sudo tee -a "$RECORD" >/dev/null
}
finished=0
KEEP=""
on_exit() {
    [ -z "$KEEP" ] || kill "$KEEP" 2>/dev/null || true
    [ -z "${dots:-}" ] || kill "$dots" 2>/dev/null || true      # "quiet"'s dots, if it was interrupted
    [ "$finished" = 1 ] && return
    [ "$CHECK" = 1 ] && return
    printf '\n%sSetup didn'"'"'t finish%s (during: %s).\n' "$R" "$N" "${STAGE:-start}" >&2
    printf '    Nothing after that step was changed. Fix what it said above and run it again:\n' >&2
    printf '      sh %s\n' "$0" >&2
    [ ! -s "$LOG" ] || printf '    To get help, send this file along: %s\n' "$LOG" >&2
}
trap on_exit EXIT
# Ctrl-C and a closed terminal end setup through on_exit too (dash runs no EXIT trap on a signal):
# the background loops above must not outlive it
trap 'exit 130' INT TERM HUP

[ "$(id -u)" != 0 ] || die "run this as your normal user, not with sudo: sh $0
    (it asks for your password when it needs it, and sets $APP up for you)"
command -v sudo >/dev/null || die "sudo is needed"

# --- what is this machine (nothing changes here) --------------------------------------------
step "Checking this computer" "This computer"
[ -r /etc/os-release ] || die "can't tell which Linux this is (no /etc/os-release)"
. /etc/os-release
case " ${ID:-} ${ID_LIKE:-} " in
    *" ubuntu "*) FAMILY=ubuntu ;;
    *" arch "*) FAMILY=arch ;;
    *) die "${PRETTY_NAME:-this system} isn't supported yet (Ubuntu 24.04, 25.10, 26.04 or Arch/CachyOS)" ;;
esac
if [ "$FAMILY" = ubuntu ]; then
    CODENAME="${UBUNTU_CODENAME:-${VERSION_CODENAME:-}}"
    # by codename, which Ubuntu's flavours and derivatives (Mint, Pop!_OS) carry too
    case "$CODENAME" in
        noble) UBUNTU=24.04 ;;
        questing) UBUNTU=25.10 ;;
        resolute) UBUNTU=26.04 ;;
        *) die "${PRETTY_NAME:-this Ubuntu} isn't supported yet: $APP needs Ubuntu 24.04, 25.10 or 26.04" ;;
    esac
    HWE_KERNEL="linux-generic-hwe-$UBUNTU"     # Ubuntu's newer kernel line, where it has one
    WAYDROID_SOURCE="deb [signed-by=$WAYDROID_KEYRING] https://repo.waydro.id/ $CODENAME main"
fi
ok "${PRETTY_NAME:-$ID}"
# Ubuntu's releases past their support: their packages stay on Ubuntu's servers for a while,
# then move to old-releases.ubuntu.com, and apt can't refresh its lists until the system upgrades
UPGRADE_HINT=""
if [ "$FAMILY" = ubuntu ] && [ "$UBUNTU" = 25.10 ]; then
    UPGRADE_HINT="upgrade to Ubuntu 26.04 (Software Updater offers it, or: sudo do-release-upgrade)"
    note "Ubuntu stopped updating 25.10 in July 2026: it gets no more security fixes. $APP works
      on it while Ubuntu still has its packages, but it's better to $UPGRADE_HINT"
fi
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
# Which card Android draws on, decided as Palemu decides it (gpu.py, mode): NVIDIA's when it shows
# the desktop or no other card can draw. A laptop's built-in graphics showing the screen beside an
# NVIDIA card (hybrid graphics) draws with the built-in one, which needs no newer kernel
drm_driver() { basename "$(readlink -f "/sys/class/drm/$1/device/driver")"; }
NVIDIA_SHOWS=0
for s in /sys/class/drm/card*-*/status; do
    [ -e "$s" ] || continue
    c="${s%/status}"
    c="${c##*/}"
    if [ "$(cat "$s" 2>/dev/null)" = connected ] && [ "$(drm_driver "${c%%-*}")" = nvidia ]; then NVIDIA_SHOWS=1; fi
done
OTHER_GPU=""
for n in /sys/class/drm/renderD*; do
    [ -e "$n/device/driver" ] || continue
    d="$(drm_driver "${n##*/}")"
    case "$d" in nvidia|faux_driver) ;; *) OTHER_GPU="${OTHER_GPU:-$d}" ;; esac
done
NVIDIA_USED=0
if [ "$NVIDIA" = 1 ] && { [ "$NVIDIA_SHOWS" = 1 ] || [ -z "$OTHER_GPU" ]; }; then NVIDIA_USED=1; fi
case "$GPUS" in
    *amdgpu*|*i915*|*xe*) ok "graphics:$GPUS" ;;
    *nvidia*) ok "graphics: NVIDIA (proprietary driver)" ;;
    *nouveau*) die "this NVIDIA card runs the open nouveau driver: install NVIDIA's own driver first
    (Ubuntu: Software & Updates > Additional Drivers), restart, then run this again" ;;
    *) note "no GPU driver found ($GPUS): Android will draw on the CPU and games will be slow" ;;
esac
if [ "$NVIDIA" = 1 ] && [ "$NVIDIA_USED" = 0 ]; then
    ok "Android draws with $OTHER_GPU, which shows your desktop (NVIDIA's card is used when it does)"
fi
if [ "$NVIDIA_USED" = 1 ] && [ ! -e /dev/nvidiactl ]; then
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
# an update of what is set up already: Palemu's own files, a few MB
[ "$IMAGES_OK" = 1 ] && [ "$UPDATE" = 1 ] && need=$NEED_GB_UPDATE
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
    # Everything Palemu needs is named here: what these packages merely recommend is left out
    # (apt_sim), which is how the video drivers of Mesa came in, and Mesa's update with them
    PKGS="waydroid python3-gbinder lxc dnsmasq-base iproute2 iptables openssl ca-certificates
          librsvg2-common python3 python3-dbus python3-gi python3-gi-cairo python3-cairo libepoxy0 libgbm1
          gir1.2-gtk-4.0 gir1.2-adw-1 gir1.2-rsvg-2.0 gir1.2-pango-1.0
          adb wl-clipboard weston xclip ffmpeg pulseaudio-utils gir1.2-shumate-1.0 pkexec"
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

if [ "$FAMILY" = arch ] && [ -n "$NEW_PKGS" ]; then
    [ ! -e /var/lib/pacman/db.lck ] || die "another package manager is running (or crashed and left its
    lock, /var/lib/pacman/db.lck): let it finish, or restart, then run this again"
    # New packages over an outdated system mix old and new libraries ("partial upgrade"), which
    # Arch doesn't support and which can break programs: the system is brought up to date first.
    # Not when nothing is installed, as when updating Palemu, nor for packages held back on
    # purpose (IgnorePkg), which pacman lists as "[ignored]" and never updates
    waiting="$(pacman -Qu 2>/dev/null | grep -vc '\[ignored\]$')" || true
    if [ "${waiting:-0}" -gt 0 ]; then
        die "$waiting system updates are waiting. Installing new packages before them can break
    programs on Arch-based systems, so update first, restart, then run this again:
      sudo pacman -Syu"
    fi
    ok "no system updates waiting (as of your last package refresh)"
fi

# Android's binder driver: in the kernel, a module at hand, or (Ubuntu) in the extra modules of
# the kernel that is running, which setup then adds. Never another kernel
binder_ok() { grep -q binder /proc/filesystems 2>/dev/null || [ -e /dev/binderfs/binder-control ]; }
binder_module() { PATH="$PATH:/usr/sbin:/sbin" modinfo binder_linux >/dev/null 2>&1; }
BINDER_PKG=""
if [ "$FAMILY" = ubuntu ] && ! binder_ok && ! binder_module && ! have_pkg "linux-modules-extra-$KERNEL"; then
    BINDER_PKG="linux-modules-extra-$KERNEL"
fi
# A kernel that can't get the driver is found here, before anything is installed
ARCH_KERNELS="Arch's own kernels (linux, linux-zen) and CachyOS's have it, linux-lts doesn't"
if binder_ok || binder_module; then
    ok "Android binder driver"
elif [ "$FAMILY" = arch ]; then
    die "this kernel ($KERNEL) has no Android binder driver, which Android needs. $ARCH_KERNELS:
    install one, restart into it, and run this again. Nothing was changed"
elif [ -z "$BINDER_PKG" ] || ! apt-cache show "$BINDER_PKG" >/dev/null 2>&1; then
    die "this kernel ($KERNEL) has no Android binder driver, which Android needs, and Ubuntu has no
    extra modules for it. If updates were installed since the computer last started, restart and
    run this again. If it's a kernel not made by Ubuntu, start Ubuntu's own (hold Shift or tap Esc
    while the computer starts: Advanced options for Ubuntu). Nothing was changed"
else
    ok "Android binder driver: in Ubuntu's extra modules for this kernel"
fi

APT_INSTALL="install --no-remove --no-install-recommends"
apt_sim() {     # apt_sim ALLOWED PKG...: what "apt-get $APT_INSTALL" would do, into $sim. Stops if it
                # would remove a package, install or change a guarded one whose name doesn't match
                # ALLOWED, or update an installed graphics library
    allowed="$1"
    shift
    # shellcheck disable=SC2086
    sim="$($APT -s $APT_INSTALL "$@" 2>&1)" || die "apt can't install $*:
$(echo "$sim" | tail -5)"
    removes="$(echo "$sim" | awk '/^Remv /{print $2}' | tr '\n' ' ')"
    [ -z "$removes" ] || die "installing $* would remove packages ($removes): stopping before installing anything"
    touched="$(echo "$sim" | awk '/^Inst /{print $2}' | grep -E "$GUARDED" | grep -Ev "$allowed" | tr '\n' ' ')"
    [ -z "$touched" ] || die "installing $* would also install or change: $touched
    Setup leaves kernels, graphics drivers and the boot loader alone, so it stops here, before
    installing anything. Your system has updates waiting that these need: install them first
    (Software Updater, or: sudo apt update && sudo apt full-upgrade), restart, and run this again"
    updated="$(echo "$sim" | awk '/^Inst / && $3 ~ /^\[/ {print $2}' | tr '\n' ' ')"
    graphics="$(echo "$updated" | tr ' ' '\n' | grep -E "$GRAPHICS" | tr '\n' ' ')"
    [ -z "$graphics" ] || die "installing $* would update your graphics libraries: $graphics
    Setup leaves them as they are, so it stops here, before installing anything. They have an
    update waiting from your system: install your system's updates yourself (Software Updater,
    or: sudo apt update && sudo apt full-upgrade), restart, and run this again"
}
apt_busy() {    # Ubuntu's own daily update is running (it starts a few minutes after the computer)
    for u in apt-daily.service apt-daily-upgrade.service; do
        case "$(systemctl is-active "$u" 2>/dev/null || true)" in active|activating) return 0 ;; esac
    done
    return 1
}
refresh() {     # apt's package lists, brought up to date
    # apt waits for the lock on installing (DPkg::Lock::Timeout) but not for the one on the lists
    tries=0
    if [ "$CHECK" = 0 ] && apt_busy; then
        printf '    waiting for Ubuntu'"'"'s own update check to finish (a few minutes at most)'
        while apt_busy && [ "$tries" -lt 60 ]; do tries=$((tries + 1)); printf '.'; sleep 5; done
        echo
    fi
    tries=0
    while :; do
        # shellcheck disable=SC2086
        quiet "refreshing the package lists" $APT_ENV $APT update && return 0
        tries=$((tries + 1))
        [ "$tries" -lt 6 ] && tail -n 12 "$LOG" 2>/dev/null | grep -qE 'Could not get lock|Unable to lock' || break
        echo "    another program is using apt: trying again in 20 seconds"
        sleep 20
    done
    [ -z "$UPGRADE_HINT" ] || die "the package lists couldn't be refreshed (above). Ubuntu $UBUNTU is past its
    support, and Ubuntu may have taken its packages off its servers: $UPGRADE_HINT,
    then run this again"
    die "the package lists couldn't be refreshed (above)"
}
fetch() {       # fetch URL FILE, with whichever of curl and wget is here (Ubuntu comes with wget)
    if command -v curl >/dev/null; then curl -fsSL "$1" -o "$2"; else wget -q "$1" -O "$2"; fi
}

# --- what will happen -----------------------------------------------------------------------
step "What setup will do" "What installing would do"
heading
if [ -n "$NEW_PKGS" ]; then
    echo "    install:$NEW_PKGS"
else
    echo "    install: nothing new (everything is there)"
fi
[ "$FAMILY" = ubuntu ] && [ ! -f "$WAYDROID_LIST" ] && echo "    add the official Waydroid package repository (repo.waydro.id, key checked),
      for Waydroid's own packages only"
[ -n "$BINDER_PKG" ] && echo "    add Ubuntu's extra modules for the kernel you are running ($BINDER_PKG):
      Android's binder driver is in them"
[ "$IMAGES_OK" = 1 ] || echo "    download Android 13 with Google Play from Waydroid's server (about 1 GB)"
echo "    install $APP and start its service, and Waydroid's; load Android's kernel module at
      startup where it isn't built in"
[ "$FAMILY" = ubuntu ] && echo "    keep the network bridge Ubuntu's lxc package adds (lxcbr0) off, as it is now"
echo "    never: remove a package, install or change a kernel, a graphics driver or the boot
      loader, change your other settings, or touch your files"
if [ "$CHECK" = 0 ] && ! ask "Go ahead?"; then
    finished=1
    echo "    Nothing was changed."
    exit 0
fi
if [ "$CHECK" = 0 ]; then
    mkdir -p "$(dirname "$LOG")"
    { echo "Palemu setup, $(date '+%Y-%m-%d %H:%M')"; echo "${PRETTY_NAME:-$ID}, Linux $KERNEL, graphics:$GPUS"; } > "$LOG"
    # the password once, here, where the question can be seen; then kept for as long as setup runs
    # (a command, not "sudo -v": that asks even where sudo is set up to need no password)
    sudo true || die "setup needs your password to install things"
    ( while sleep 50; do sudo -n true 2>/dev/null || exit 0; done ) </dev/null >/dev/null 2>&1 &
    KEEP=$!
fi

# --- packages -------------------------------------------------------------------------------
step "Installing what $APP needs" "Packages"
# Waydroid's signing key, fetched and checked against the one expected, where apt looks for it
waydroid_key() {
    tools=""
    command -v gpg >/dev/null || tools="gpg"
    command -v curl >/dev/null || command -v wget >/dev/null || tools="$tools wget"
    if [ -n "$tools" ]; then    # to fetch and check the key with
        refresh
        # shellcheck disable=SC2086
        apt_sim '^$' $tools
        # shellcheck disable=SC2086
        quiet "installing$tools" $APT_ENV $APT $APT_INSTALL -y $tools
        for p in $tools; do record package "$p"; done
    fi
    TMPKEY="$(mktemp)"
    fetch "$WAYDROID_KEY_URL" "$TMPKEY" || { rm -f "$TMPKEY"; die "couldn't download Waydroid's signing key"; }
    # the file becomes the keyring apt trusts for that repository: it must hold Waydroid's key and
    # nothing else (a second key in it could sign packages too)
    KEYS="$(gpg --show-keys --with-colons "$TMPKEY" 2>/dev/null)"
    COUNT="$(echo "$KEYS" | grep -c '^pub:')" || true
    FPR="$(echo "$KEYS" | awk -F: '$1 == "fpr" {print $10; exit}')"
    [ "$COUNT" = 1 ] && [ "$FPR" = "$WAYDROID_KEY_FPR" ] || { rm -f "$TMPKEY"; die "Waydroid's signing key isn't the expected one
    (got ${FPR:-nothing} and $COUNT key(s), expected only $WAYDROID_KEY_FPR): not adding the repository"; }
    sudo install -Dm644 "$TMPKEY" "$WAYDROID_KEYRING"
    rm -f "$TMPKEY"
}
if [ "$FAMILY" = ubuntu ]; then
    if [ ! -f "$WAYDROID_LIST" ]; then
        if [ "$CHECK" = 0 ]; then
            waydroid_key
            # only Waydroid's own packages come from it: nothing there can ever take the place of
            # one of Ubuntu's
            printf 'Package: *\nPin: origin repo.waydro.id\nPin-Priority: -1\n\nPackage: %s\nPin: origin repo.waydro.id\nPin-Priority: 500\n' \
                "$WAYDROID_NAMES" | sudo tee "$WAYDROID_PIN" >/dev/null
            record file "$WAYDROID_PIN"
            echo "$WAYDROID_SOURCE" | sudo tee "$WAYDROID_LIST" >/dev/null
            record repo "$WAYDROID_LIST"
            record key "$WAYDROID_KEYRING"
            ok "Waydroid repository added (key $WAYDROID_KEY_FPR checked)"
        else
            would "add https://repo.waydro.id/ $CODENAME, key $WAYDROID_KEY_FPR"
        fi
    elif ! grep -Eq "^[[:space:]]*deb[[:space:]].*repo\.waydro\.id/?[[:space:]]+$CODENAME[[:space:]]" "$WAYDROID_LIST"; then
        # Waydroid's packages for another Ubuntu: this one was upgraded since, which also switched
        # them off. A file that names this Ubuntu, however it is written, is left as it is
        if [ "$CHECK" = 0 ]; then
            if [ ! -f "$WAYDROID_KEYRING" ]; then
                waydroid_key
                record key "$WAYDROID_KEYRING"
            fi
            echo "$WAYDROID_SOURCE" | sudo tee "$WAYDROID_LIST" >/dev/null
            ok "Waydroid repository moved to Ubuntu $UBUNTU's packages"
        else
            would "move the Waydroid repository to https://repo.waydro.id/ $CODENAME"
        fi
    else
        ok "Waydroid repository already set up"
    fi
    # updating Palemu with nothing to install needs no lists: any broken repository of the
    # user's would stop it
    [ "$UPDATE" = 1 ] && [ -z "$NEW_PKGS$BINDER_PKG" ] || refresh
    if [ -n "$NEW_PKGS" ] && [ "$CHECK" = 0 ]; then
        # A dry run first: setup never lets apt remove a package, or bring in or change a kernel
        # or a graphics driver. Only what is missing is named: what is installed stays at the
        # version it has, unless one of the new packages needs it newer
        # shellcheck disable=SC2086
        apt_sim '^$' $NEW_PKGS
        ok "apt adds $(echo "$sim" | grep -c '^Inst ') packages, removes none and leaves your graphics drivers as they are"
        if [ -n "$updated" ]; then
            note "these are installed already, and the new packages need them newer: $updated"
            if ! ask "Update them and go on?"; then
                finished=1
                echo "    Nothing was installed. Waydroid's repository was added: sudo sh $HERE/scripts/uninstall.sh --undo-setup"
                echo "    takes it out again."
                exit 0
            fi
        fi
        LXCNET_BEFORE="$(systemctl is-enabled lxc-net 2>/dev/null || true)"
        # shellcheck disable=SC2086
        quiet "installing $(echo "$sim" | grep -c '^Inst ') packages (a few minutes)" $APT_ENV $APT $APT_INSTALL -y $NEW_PKGS ||
            die "apt couldn't install what $APP needs (above). Nothing else was changed"
        for p in $NEW_PKGS; do record package "$p"; done
        # Ubuntu's lxc turns on a bridge of its own (lxcbr0, 10.0.3.0/24) that Palemu doesn't use
        # and that can clash with a network: off again, as it was before. Masked, since lxc.service
        # asks for it at every boot, disabled or not
        if [ "$LXCNET_BEFORE" != enabled ] && [ "$(systemctl is-enabled lxc-net 2>/dev/null || true)" = enabled ]; then
            sudo systemctl mask --now lxc-net >/dev/null 2>&1 || true
            record service-masked lxc-net
        fi
    fi
else
    if [ -n "$NEW_PKGS" ]; then
        # --noconfirm answers pacman's own questions with their defaults: a conflict that would
        # remove a package defaults to no, and the install stops with nothing changed
        # shellcheck disable=SC2086
        quiet "installing packages (a few minutes)" pacman -S --needed --noconfirm $PKGS || die "pacman couldn't install what $APP needs (above).
    If it couldn't download them, update first, restart, and run this again:
      sudo pacman -Syu"
        for p in $NEW_PKGS; do record package "$p"; done
    fi
fi
[ "$CHECK" = 1 ] || ok "packages installed"

# --- kernel ---------------------------------------------------------------------------------
step "Checking the kernel" "Kernel"
REBOOT=0
LOADED=0
if ! binder_ok; then
    run modprobe binder_linux 2>/dev/null && LOADED=1 || true
fi
if ! binder_ok && [ -n "$BINDER_PKG" ]; then
    if ! apt-cache show "$BINDER_PKG" >/dev/null 2>&1; then
        note "Ubuntu has no extra modules for this kernel ($BINDER_PKG)"
    elif [ "$CHECK" = 1 ]; then
        would "install $BINDER_PKG (modules for the kernel that is running) and load binder_linux"
    else
        note "the Android binder driver is in Ubuntu's extra modules for this kernel: installing them"
        apt_sim "^linux-modules-extra-$KERNEL\$" "$BINDER_PKG"      # these modules, and no kernel
        # shellcheck disable=SC2086
        quiet "installing $BINDER_PKG" $APT_ENV $APT $APT_INSTALL -y "$BINDER_PKG" ||
            die "apt couldn't install $BINDER_PKG (above). Nothing about your kernel was changed"
        record package "$BINDER_PKG"
        sudo modprobe binder_linux 2>/dev/null && LOADED=1 || true
    fi
fi
if binder_ok; then
    [ "$LOADED" = 0 ] || ok "Android binder driver loaded"
    # a module we had to load: load it at every boot too (built-in drivers need nothing)
    if [ "$LOADED" = 1 ] && [ ! -f /etc/modules-load.d/palemu.conf ]; then
        if [ "$CHECK" = 1 ]; then would "load binder_linux at boot"
        else
            echo binder_linux | sudo tee /etc/modules-load.d/palemu.conf >/dev/null
            record file /etc/modules-load.d/palemu.conf
        fi
    fi
elif [ "$CHECK" = 0 ]; then
    if [ "$FAMILY" = arch ]; then
        die "this kernel's Android binder driver ($KERNEL) didn't load. $ARCH_KERNELS:
    install one, restart into it, and run this again"
    fi
    die "this kernel ($KERNEL) has no Android binder driver. Nothing about your kernel was changed"
fi

candidate() { apt-cache policy "$1" 2>/dev/null | awk '/Candidate:/{print $2}'; }
kernel_build() { echo "$1" | sed 's/^\([0-9]*\.[0-9]*\.[0-9]*-[0-9]*\).*/\1/'; }    # 7.0.0-44.44~24.04.1 -> 7.0.0-44
back_hint() {
    echo "    If the screen stays black after a restart: restart again, hold Shift (or tap Esc) while"
    echo "    the computer starts, pick 'Advanced options for Ubuntu' and the kernel ending in $KERNEL."
}

# NVIDIA on Ubuntu, on a kernel too old for Android's graphics. Setup says what would help, and
# changes the kernel only with --with-kernel, and then only when all of this holds:
#   - the computer follows Ubuntu's own kernels (linux-generic), and Ubuntu offers one new enough
#   - NVIDIA's driver comes ready-made from Ubuntu for exactly that kernel (linux-modules-nvidia-*):
#     one built on this computer (DKMS) may not build for it, and the new kernel would then start
#     with no driver (a black or slow screen)
#   - apt would remove nothing, and leave the NVIDIA driver the running kernel uses as it is
#   - /boot has room for a second kernel
# The kernel in use stays installed, and stays in the boot menu.
ubuntu_nvidia_kernel() {
    cand="$(candidate "linux-image-generic-hwe-$UBUNTU")"
    if [ -z "$cand" ] || [ "$cand" = "(none)" ] || ! version_at_least "$cand" "$NVIDIA_MIN_KERNEL"; then
        if [ "$UBUNTU" = 25.10 ]; then
            note "Ubuntu 25.10 has no newer kernel; Ubuntu 26.04 comes with one new enough"
        else
            note "Ubuntu doesn't offer a kernel that new yet"
        fi
        return 0
    fi
    if have_pkg "linux-image-generic-hwe-$UBUNTU"; then
        note "that kernel ($(kernel_build "$cand")) comes with your system's own updates, with NVIDIA's driver for
      it: install them (Software Updater, or: sudo apt update && sudo apt full-upgrade), restart,
      and run this again"
        return 0
    fi
    if [ "$WITH_KERNEL" = 0 ]; then
        note "Ubuntu's newer kernel ($(kernel_build "$cand")) would do it. Setup leaves your kernel alone unless
      you ask for it:  sh $0 --with-kernel
      (it first checks that NVIDIA's driver exists for that kernel, and keeps the kernel you have)"
        return 0
    fi
    if ! have_pkg linux-image-generic; then
        note "this computer doesn't follow Ubuntu's standard kernel (linux-generic): leaving its kernel alone"
        return 0
    fi
    mine="$(dpkg-query -W -f='${Package} ${Status}\n' 'linux-modules-nvidia-*-generic' 2>/dev/null |
            awk '$2 == "install" && $3 == "ok" && $4 == "installed" {print $1}' |
            grep -E '^linux-modules-nvidia-[0-9]+(-server)?(-open)?-generic$' || true)"
    if [ -z "$mine" ]; then
        note "NVIDIA's driver here isn't one of Ubuntu's ready-made ones (linux-modules-nvidia-*): it is built
      on this computer for each kernel, and may not build for the new one. Leaving the kernel alone"
        return 0
    fi
    extra=""
    for m in $mine; do
        have="$(candidate "$m-hwe-$UBUNTU")"
        if [ "$(kernel_build "${have:-none}")" != "$(kernel_build "$cand")" ]; then
            note "Ubuntu has no NVIDIA driver for its newer kernel that matches yours ($m): the new kernel
      would start without one. Leaving the kernel alone"
            return 0
        fi
        extra="$extra $m-hwe-$UBUNTU"
    done
    boot_kb="$(df -Pk /boot 2>/dev/null | awk 'NR == 2 {print $4}')"
    if [ "${boot_kb:-0}" -lt $((BOOT_NEED_MB * 1024)) ]; then
        note "/boot has $((${boot_kb:-0} / 1024)) MB free; a second kernel needs about $BOOT_NEED_MB MB. Leaving the kernel alone"
        return 0
    fi
    # shellcheck disable=SC2086
    sim="$($APT -s install $HWE_KERNEL $extra 2>&1)" || {
        note "apt can't install Ubuntu's newer kernel ($(echo "$sim" | tail -1)). Leaving the kernel alone"
        return 0; }
    if echo "$sim" | grep -q '^Remv '; then
        note "installing Ubuntu's newer kernel would remove packages. Leaving the kernel alone"
        return 0
    fi
    # the driver's other half (its libraries) may not change: the kernel in use needs it as it is
    changed="$(echo "$sim" | awk '/^Inst / && $3 ~ /^\[/ {print $2}' |
               grep -E '^(nvidia-|libnvidia-|xserver-xorg-video-nvidia)' | tr '\n' ' ')"
    if [ -n "$changed" ]; then
        note "NVIDIA's driver has an update waiting ($changed). Install your system's updates first
      (Software Updater), restart, and run this again with --with-kernel"
        return 0
    fi
    if [ "$CHECK" = 1 ]; then
        heading
        echo "    would install, after asking: $HWE_KERNEL$extra"
        return 0
    fi
    echo "    Ubuntu's newer kernel ($(kernel_build "$cand")) can be installed beside the one you have, with NVIDIA's"
    echo "    driver for it:  $HWE_KERNEL$extra"
    echo "    Your kernel ($KERNEL) stays installed, and you restart afterwards."
    back_hint
    if ! ask_no "Install it?"; then
        note "kernel left as it is: Android will draw on the CPU on this computer"
        return 0
    fi
    # shellcheck disable=SC2086
    if ! sudo $APT install -y --no-remove $HWE_KERNEL $extra; then
        printf '\n%sThe kernel install did not finish%s (apt says why, above).\n' "$R" "$N" >&2
        echo "    The kernel you are running ($KERNEL) is still installed. Before you restart, let apt" >&2
        echo "    finish:  sudo dpkg --configure -a && sudo apt-get install -f" >&2
        back_hint >&2
        die "the kernel install did not finish"
    fi
    record package "$HWE_KERNEL"
    for m in $extra; do record package "$m"; done
    REBOOT=1
}

if [ "$NVIDIA" = 1 ] && [ "$NVIDIA_USED" = 0 ] && ! version_at_least "$KERNEL" "$NVIDIA_MIN_KERNEL"; then
    ok "kernel $KERNEL"
    note "a screen plugged into the NVIDIA card would move Android onto it, which needs Linux
      $NVIDIA_MIN_KERNEL or newer for its graphics: there Android would draw on the CPU"
elif [ "$NVIDIA_USED" = 1 ] && ! version_at_least "$KERNEL" "$NVIDIA_MIN_KERNEL"; then
    note "NVIDIA needs Linux $NVIDIA_MIN_KERNEL or newer for Android's graphics; this is $KERNEL.
      Until then Android draws on the CPU here: everything works, but games are slow"
    if [ "$FAMILY" = ubuntu ]; then
        ubuntu_nvidia_kernel
    else
        note "update your kernel for GPU graphics"
    fi
else
    ok "kernel $KERNEL"
fi

# --- Android image --------------------------------------------------------------------------
step "Setting up Android (Waydroid's official Android 13 with Google Play)" "Android"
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
    [ "$CHECK" = 1 ] || note "downloading the Android image from Waydroid's server: about 1 GB, it takes a while"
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
step "Installing $APP" "$APP"
quiet "copying $APP in and starting its service" sh "$HERE/scripts/install.sh" || die "$APP couldn't be installed (above)"

if [ "$CHECK" = 1 ]; then
    # the stages after this one (a first device, trying Android) have nothing to check beforehand
    finished=1
    printf '\n%s==> Result%s\n' "$B" "$N"
    if [ "$NOTES" = 0 ]; then
        printf '    %s✓ Ready:%s %s should install and run on this computer.\n' "$G" "$N" "$APP"
    else
        printf '    %s✓ Ready, with %s to know%s (the lines marked ! above): %s should install on this computer.\n' \
            "$G" "$([ "$NOTES" = 1 ] && echo "1 thing" || echo "$NOTES things")" "$N" "$APP"
    fi
    echo "    What a check can't tell: whether Android's picture shows on this computer's graphics."
    echo "    Installing tries that as its last step, and says so if it doesn't."
    echo
    echo "    Nothing was changed. To install:"
    case "$0" in
        */palemu/install/*) echo "      curl -sSfL https://palemu.com/install.sh | sh" ;;
        *) echo "      sh $0" ;;
    esac
    exit 0
fi

if [ "$REBOOT" = 1 ]; then
    step "Almost done"
    note "restart the computer to start the new kernel, then run this again to finish:"
    printf '      sh %s\n' "$0"
    finished=1
    exit 0
fi

# An update leaves the devices as they are: none is created, and none is started to try Android
if [ "$UPDATE" = 1 ]; then
    finished=1
    step "Done"
    # for Palemu's window, which offers to restart once the update is complete, not before
    mkdir -p "$(dirname "$LOG")" && touch "$(dirname "$LOG")/updated" || true
    echo "    $APP is updated. If its window is open, restart it from there to use the new version."
    exit 0
fi

# --- the first device -----------------------------------------------------------------------
step "Your first Android device"
if "$CMD" list 2>/dev/null | awk 'NR > 1 && $1 != "0"' | grep -q .; then
    ok "you already have one"
elif ask "Create one now (portrait, for phone games)?"; then
    "$CMD" create --name "Account 1" --width 720 --height 1600 --dpi 320 --device pixel_7 >/dev/null
    ok "created 'Account 1'"
fi

# --- does it run? ---------------------------------------------------------------------------
# Installing says nothing about this computer's graphics: Android is started once, and asked for
# a picture of its screen (palemu selftest). It stays open in its window when it works.
WORKS=""
step "Trying it out"
if [ "$TEST" = 0 ]; then
    note "skipped (--no-test)"
elif ! "$CMD" list 2>/dev/null | awk 'NR > 1 && $1 != "0"' | grep -q .; then
    note "no device to try it with"
else
    echo "    starting Android in its window: the first start takes a minute or two"
    rc=0
    tried="$("$CMD" selftest --keep 2>&1)" || rc=$?
    { echo; echo "=== palemu selftest (exit $rc)"; echo "$tried"; } >> "$LOG"
    told="$(echo "$tried" | grep -v '^Starting Android' | grep -v '^To get help' | head -3)"
    case "$rc" in
        0) WORKS=1; ok "$told" ;;
        2) note "couldn't try it here: $told" ;;
        *) WORKS=0; printf '    %s✗%s %s\n' "$R" "$N" "$told" ;;
    esac
fi

finished=1
if [ "$WORKS" = 0 ]; then
    step "Installed, but Android didn't run here"
    echo "    $APP is installed and nothing on your system is broken, but Android didn't start on this"
    echo "    computer, so $APP won't be of use as it is. The line marked ✗ above says why."
    echo "    To get help, send the file this command makes:  $CMD report"
    echo "    To remove $APP again: sudo /usr/lib/palemu/uninstall.sh --undo-setup"
    exit 3
fi
step "Done"
if [ "$WORKS" = 1 ]; then
    echo "    Android is running in its window. Next time, open '$APP' from your app grid."
else
    echo "    Open '$APP' from your app grid, or start your device from the terminal:"
    echo "      $CMD start 1"
fi
echo "    Each Google account gets its own device: 'Clone' one in the app (it starts signed out)."
echo "    To remove $APP later: sudo /usr/lib/palemu/uninstall.sh (add --purge to remove devices too)"
