#!/bin/bash
# uninstall.sh: stops Disk Cleanup and removes the app and its login item. Keeps logs and the script.
LABEL="local.disk-cleanup"
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
rm -f "$HOME/Library/LaunchAgents/$LABEL.plist"
launchctl bootout "gui/$(id -u)/$LABEL.scheduled" 2>/dev/null || true   # the daily clean-up, if set
rm -f "$HOME/Library/LaunchAgents/$LABEL.scheduled.plist"
rm -rf "$HOME/Applications/DiskCleanup.app"
rm -f "$HOME/.local/bin/disk-cleanup"
echo "Removed Disk Cleanup. Kept: settings (~/.config/disk-cleanup), logs (~/Library/Logs/DiskCleanup), backups (~/Library/Application Support/DiskCleanup)."
