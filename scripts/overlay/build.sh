#!/bin/sh
# SPDX-License-Identifier: GPL-3.0-or-later
# Build data/overlay/PalemuSharedFolder.apk from the sources next to this script: the resource
# overlay that has Android's media provider serve the shared folder without caching
# (palemu/daemon/sharing.py). The APK is checked in, so an install needs none of this.
#   sh scripts/overlay/build.sh            build it
#   sh scripts/overlay/build.sh --check    is the checked-in one what these sources make?
# Needs a JDK (keytool) and the Android SDK's build tools and one platform, in $ANDROID_HOME or
# ~/Android/Sdk. Android takes any signature on an overlay that comes with the system, so each
# build signs with a key of its own and throws it away: two builds differ in the signature only,
# and --check compares what is signed (the manifest and the resources).
set -eu
SRC="$(cd "$(dirname "$0")" && pwd)"
OUT="$SRC/../../data/overlay/PalemuSharedFolder.apk"
SDK="${ANDROID_HOME:-$HOME/Android/Sdk}"
newest() { ls -d "$1"/*/ 2>/dev/null | sort -V | tail -n 1; }
TOOLS="$(newest "$SDK/build-tools")"
JAR="$(newest "$SDK/platforms")android.jar"
for f in "${TOOLS}aapt2" "${TOOLS}zipalign" "${TOOLS}apksigner" "$JAR"; do
    [ -e "$f" ] || { echo "missing $f: install the Android SDK's build tools and a platform" >&2; exit 1; }
done
command -v keytool >/dev/null || { echo "missing keytool: install a JDK" >&2; exit 1; }

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
"${TOOLS}aapt2" compile --dir "$SRC/res" -o "$TMP/res.zip"
# without the SDK's own version in the manifest: the same bytes whichever platform is installed
"${TOOLS}aapt2" link -o "$TMP/unsigned.apk" -I "$JAR" --manifest "$SRC/AndroidManifest.xml" \
    --min-sdk-version 33 --target-sdk-version 33 --no-compile-sdk-metadata "$TMP/res.zip"

if [ "${1:-}" = "--check" ]; then
    for entry in AndroidManifest.xml resources.arsc; do
        unzip -p "$TMP/unsigned.apk" "$entry" > "$TMP/built"
        unzip -p "$OUT" "$entry" > "$TMP/kept"
        cmp -s "$TMP/built" "$TMP/kept" || { echo "$entry differs from the checked-in APK's" >&2; exit 1; }
    done
    echo "the checked-in APK is what these sources make"
    exit 0
fi

"${TOOLS}zipalign" -f 4 "$TMP/unsigned.apk" "$TMP/aligned.apk"
keytool -genkeypair -keystore "$TMP/key.jks" -storepass palemu -keypass palemu -alias overlay \
    -keyalg RSA -keysize 2048 -validity 36500 -dname "CN=Palemu shared folder overlay" 2>/dev/null
"${TOOLS}apksigner" sign --ks "$TMP/key.jks" --ks-pass pass:palemu --out "$TMP/signed.apk" "$TMP/aligned.apk"
"${TOOLS}apksigner" verify "$TMP/signed.apk"
mkdir -p "$(dirname "$OUT")"
cp "$TMP/signed.apk" "$OUT"
echo "$OUT ($(wc -c < "$OUT") bytes)"
