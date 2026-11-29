#!/bin/bash
# install_notifications_launchagent.sh — run notifications_export.py whenever a
# notification arrives, headless.
#
# Notification Center deletes a notification from its database when you clear
# it, so an hourly run would miss things. This LaunchAgent watches the database
# files and runs the export when they change (at most every 15s), with a run
# every 5 minutes as a backstop.
#
# Like install_launchagent.sh, it execs the interpreter directly, so Full Disk
# Access is granted to that interpreter once (path printed at the end). If the
# Messages LaunchAgent already uses the same python3, it already has FDA.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PYTHON="${PYTHON:-$(command -v python3)}"
PYREAL="$("$PYTHON" -c 'import sys; print(sys.executable)')"
INTERVAL="${INTERVAL:-300}"   # backstop, in seconds

DB="$("$PYREAL" "$SCRIPT_DIR/notifications_export.py" --print-db-path)"
LABEL="com.joemoser.notifications-export"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
LOG="$HOME/Library/Logs/notifications-export.log"

mkdir -p "$HOME/Library/LaunchAgents" "$HOME/Library/Logs"

cat > "$PLIST" <<PLIST_EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>$LABEL</string>
    <key>ProgramArguments</key>
    <array>
        <string>$PYREAL</string>
        <string>$SCRIPT_DIR/notifications_export.py</string>
    </array>
    <key>WatchPaths</key>
    <array>
        <string>$DB</string>
        <string>$DB-wal</string>
    </array>
    <key>ThrottleInterval</key>
    <integer>15</integer>
    <key>StartInterval</key>
    <integer>$INTERVAL</integer>
    <key>RunAtLoad</key>
    <true/>
    <key>ProcessType</key>
    <string>Background</string>
    <key>StandardOutPath</key>
    <string>$LOG</string>
    <key>StandardErrorPath</key>
    <string>$LOG</string>
</dict>
</plist>
PLIST_EOF

launchctl unload "$PLIST" 2>/dev/null || true
launchctl load "$PLIST"

echo "Installed LaunchAgent: $PLIST"
echo "  watches $DB"
echo "  plus a run every ${INTERVAL}s, logging to $LOG"
echo
echo "If the log shows a Full Disk Access error, grant FDA to:"
echo "  $PYREAL"
echo "  (System Settings → Privacy & Security → Full Disk Access → +;"
echo "   reveal it with: open -R \"$PYREAL\")"
echo
echo "To remove later:  launchctl unload \"$PLIST\" && rm \"$PLIST\""
