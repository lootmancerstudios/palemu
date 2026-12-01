#!/bin/sh
# SPDX-License-Identifier: GPL-3.0-or-later
#
# Palemu's one-line installer: fetches this release, checks that it is the file it should be,
# unpacks it and runs its setup (scripts/setup.sh, which shows what it will do and asks first).
#   wget -qO- https://palemu.com/install.sh | sh          (Ubuntu comes with wget)
#   curl -sSfL https://palemu.com/install.sh | sh
# (the website passes that address on to the newest release's install.sh)
#   ... | sh -s -- --check                                 options go to setup: --check changes nothing
#
# scripts/make-release.sh fills in the version and the archive's checksum below and writes the
# result to dist/install.sh, which is published with the release beside the archive.
set -eu

VERSION="@VERSION@"
SHA256="@SHA256@"
# the release's own files, where they are published
BASE="${PALEMU_BASE:-https://github.com/lootmancerstudios/palemu/releases/download/v$VERSION}"

die() { printf '\nPalemu was not installed: %s\n' "$*" >&2; exit 1; }

# everything in a function, called on the last line: a download cut short runs nothing
main() {
    [ "$(id -u)" != 0 ] || die "run this as your normal user, not as root or with sudo
    (setup asks for your password when it needs it)"
    command -v tar >/dev/null && command -v sha256sum >/dev/null || die "tar and sha256sum are needed"
    name="palemu-$VERSION"
    dir="${XDG_CACHE_HOME:-$HOME/.cache}/palemu/install"
    rm -rf "$dir"
    mkdir -p "$dir"
    echo "Fetching Palemu $VERSION..."
    if command -v curl >/dev/null; then
        curl -sSfL "$BASE/$name.tar.gz" -o "$dir/$name.tar.gz" || die "couldn't download $BASE/$name.tar.gz"
    elif command -v wget >/dev/null; then
        wget -q "$BASE/$name.tar.gz" -O "$dir/$name.tar.gz" || die "couldn't download $BASE/$name.tar.gz"
    else
        die "curl or wget is needed to download it"
    fi
    echo "$SHA256  $dir/$name.tar.gz" | sha256sum -c - >/dev/null 2>&1 ||
        die "the download isn't the file it should be (its checksum is wrong). Try again;
    if it keeps happening, don't install it"
    tar xzf "$dir/$name.tar.gz" -C "$dir"
    setup="$dir/$name/scripts/setup.sh"
    [ -f "$setup" ] || die "the download holds no setup"
    # setup asks before it changes anything: from the keyboard, not from the pipe this script came through
    if [ -t 0 ]; then
        exec sh "$setup" "$@"
    elif (: < /dev/tty) 2>/dev/null; then
        exec sh "$setup" "$@" < /dev/tty
    fi
    for a in "$@"; do
        case "$a" in --yes|-y|--check|-h|--help) exec sh "$setup" "$@" < /dev/null ;; esac
    done
    die "there is no keyboard to ask you on. Add --yes to go ahead without questions:
    ... | sh -s -- --yes"
}

main "$@"
