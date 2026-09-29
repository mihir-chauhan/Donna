#!/bin/bash
# Build "Donna Ears.app" into DEST_DIR (ad-hoc signed). Idempotent.
#   donna/ears/build.sh "$HOME/Library/Application Support/Donna"
set -euo pipefail

DEST="${1:?usage: build.sh DEST_DIR}"
HERE="$(cd "$(dirname "$0")" && pwd)"
APP="$DEST/Donna Ears.app"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

# Info.plist is also embedded in the binary (__TEXT,__info_plist) so the
# usage description is found even if something runs the executable directly.
xcrun swiftc -O -swift-version 5 \
    -module-cache-path "$TMP/modcache" \
    -Xlinker -sectcreate -Xlinker __TEXT -Xlinker __info_plist \
    -Xlinker "$HERE/Info.plist" \
    -o "$TMP/donna-ears" "$HERE/main.swift"

mkdir -p "$APP/Contents/MacOS"
cp "$HERE/Info.plist" "$APP/Contents/Info.plist"
mv -f "$TMP/donna-ears" "$APP/Contents/MacOS/donna-ears"
codesign --force --sign - --identifier com.donna.ears "$APP"
echo "$APP"
