#!/bin/bash
# build.sh: builds build/DiskCleanup.app from app/, ad-hoc signed. Installs nothing.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")" && pwd)"
APP="$ROOT/build/DiskCleanup.app"
rm -rf "$APP"; mkdir -p "$APP/Contents/MacOS"
touch "$ROOT/build/.metadata_never_index"  # Spotlight should find only the installed copy
compile() { xcrun swiftc -swift-version 5 -target arm64-apple-macos14.0 -O -framework AppKit \
  -o "$APP/Contents/MacOS/DiskCleanup" "$ROOT/app/main.swift"; }
# Xcode refuses to run until its licence is accepted; the Command Line Tools compiler does not need that.
compile || { [ -d /Library/Developer/CommandLineTools ] && DEVELOPER_DIR=/Library/Developer/CommandLineTools compile; }
cp "$ROOT/app/Info.plist" "$APP/Contents/Info.plist"
mkdir -p "$APP/Contents/Resources"
cp "$ROOT/bin/disk_cleanup.py" "$APP/Contents/Resources/disk_cleanup.py"
cp "$ROOT/README.md" "$APP/Contents/Resources/README.md"
plutil -lint "$APP/Contents/Info.plist" >/dev/null
codesign -s - --force "$APP" && codesign --verify "$APP"
echo "Built $APP"
