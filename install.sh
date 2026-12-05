#!/bin/bash
# install.sh: copies the app to ~/Applications, starts it at login (LaunchAgent), starts it now.
# Safe to run again. Undo with uninstall.sh. No sudo, nothing outside your home folder.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")" && pwd)"
LABEL="local.disk-cleanup"; DOMAIN="gui/$(id -u)"
APP="$HOME/Applications/DiskCleanup.app"; PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
[ -x "$ROOT/build/DiskCleanup.app/Contents/MacOS/DiskCleanup" ] || { echo "Run $ROOT/build.sh first." >&2; exit 1; }
launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
mkdir -p "$HOME/Applications" "$HOME/Library/LaunchAgents"
rm -rf "$APP"; ditto "$ROOT/build/DiskCleanup.app" "$APP"
rm -rf "$ROOT/build/DiskCleanup.app"  # only the installed copy should exist (Spotlight, Finder)
cat > "$PLIST" <<PL
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key><array><string>$APP/Contents/MacOS/DiskCleanup</string></array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict>
  <key>ProcessType</key><string>Interactive</string>
  <key>LimitLoadToSessionType</key><string>Aqua</string>
</dict>
</plist>
PL
plutil -lint "$PLIST" >/dev/null
launchctl bootstrap "$DOMAIN" "$PLIST"
mkdir -p "$HOME/.local/bin"
ln -sf "$APP/Contents/Resources/disk_cleanup.py" "$HOME/.local/bin/disk-cleanup"
chmod +x "$APP/Contents/Resources/disk_cleanup.py"
/usr/bin/python3 "$APP/Contents/Resources/disk_cleanup.py" --init-config >/dev/null
echo "Installed $APP; it starts at login and is running now (menu bar: drive icon with free space). Terminal: disk-cleanup [--apply]. Settings: ~/.config/disk-cleanup/config.ini"
