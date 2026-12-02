#!/bin/sh
# SPDX-License-Identifier: GPL-3.0-or-later
# Build dist/palemu-<version>.tar.gz, the file to hand out: unpack it and run
# "sh scripts/setup.sh" inside. Made from the committed tree only (git archive), so a
# half-edited checkout can't leak into it; refuses to run with uncommitted changes.
set -eu
cd "$(dirname "$0")/.."
VERSION="$(sed -n 's/^__version__ = "\(.*\)"/\1/p' palemu/__init__.py)"
[ -n "$VERSION" ] || { echo "no version in palemu/__init__.py" >&2; exit 1; }
if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
    echo "commit your changes first: the release is built from what is committed" >&2
    exit 1
fi
NAME="palemu-$VERSION"
mkdir -p dist
# what an install needs, plus the license and the assembly sources of the binary patches
# (scripts/patches: the source of bytes the daemon writes into Android's libraries)
git archive --format=tar --prefix="$NAME/" HEAD \
    palemu data scripts README.md LICENSE NOTICE CHANGELOG.md CONTRIBUTING.md SECURITY.md | gzip -9n > "dist/$NAME.tar.gz"
( cd dist && sha256sum "$NAME.tar.gz" > "$NAME.tar.gz.sha256" )
# the one-line installer for this release, published with it beside the archive
SUM="$(cut -d' ' -f1 "dist/$NAME.tar.gz.sha256")"
sed -e "s/@VERSION@/$VERSION/" -e "s/@SHA256@/$SUM/" scripts/web-install.sh > dist/install.sh
echo "dist/$NAME.tar.gz ($(du -h "dist/$NAME.tar.gz" | cut -f1)), built from $(git rev-parse --short HEAD)"
cat "dist/$NAME.tar.gz.sha256"
