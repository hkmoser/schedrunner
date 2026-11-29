#!/bin/bash
# install_notifications_launchagent.sh — keep notifications_export.py --watch
# running in the background, headless.
#
# Notifications can disappear from the Mac within seconds: clearing one on the
# iPhone clears it here too, and apps withdraw their own once you've read them
# elsewhere. So instead of a schedule, the exporter stays running, checks the
# database every 2 seconds and exports whenever it changes. launchd starts it
# at login and restarts it if it ever exits.
#
# Like install_launchagent.sh, it execs the interpreter directly, so Full Disk
# Access is granted to that interpreter once (path printed at the end). If the
# Messages LaunchAgent already uses the same python3, it already has FDA.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PYTHON="${PYTHON:-$(command -v python3)}"
PYREAL="$("$PYTHON" -c 'import sys; print(sys.executable)')"
INTERVAL="${INTERVAL:-2}"   # seconds between checks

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
        <string>--watch</string>
        <string>--interval</string>
        <string>$INTERVAL</string>
    </array>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
    <key>ThrottleInterval</key>
    <integer>30</integer>
    <key>StandardOutPath</key>
    <string>$LOG</string>
    <key>StandardErrorPath</key>
    <string>$LOG</string>
</dict>
</plist>
PLIST_EOF

# Replaces the earlier version of this agent (same label) if it's installed.
launchctl unload "$PLIST" 2>/dev/null || true
launchctl load "$PLIST"

echo "Installed LaunchAgent: $PLIST"
echo "  checks every ${INTERVAL}s, restarts if it exits, logs to $LOG"
echo
echo "If the log shows a Full Disk Access error, grant FDA to:"
echo "  $PYREAL"
echo "  (System Settings → Privacy & Security → Full Disk Access → +;"
echo "   reveal it with: open -R \"$PYREAL\")"
echo
echo "Keep the Mac awake, or notifications stop arriving while it sleeps:"
echo "  System Settings → Energy → Prevent automatic sleeping when the display is off"
echo
echo "To remove later:  launchctl unload \"$PLIST\" && rm \"$PLIST\""
