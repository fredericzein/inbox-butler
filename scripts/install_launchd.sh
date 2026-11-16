#!/bin/zsh
# Start Inbox Butler automatically at login and restart it if it crashes (macOS launchd).
#
#   ./scripts/install_launchd.sh              install (or reinstall after code changes) and start
#   ./scripts/install_launchd.sh --status     is it running?
#   ./scripts/install_launchd.sh --uninstall  stop it and remove it from login
#
# Logs: ~/Library/Logs/inbox-butler.log   (IDs and counts only, never email bodies or secrets)
set -euo pipefail

LABEL="local.inbox-butler"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
LOG="$HOME/Library/Logs/inbox-butler.log"
PROJECT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
DOMAIN="gui/$(id -u)"

case "${1:-}" in
  --status)
    if launchctl print "$DOMAIN/$LABEL" >/dev/null 2>&1; then
      launchctl print "$DOMAIN/$LABEL" | grep -E "^\s*(state|pid|last exit code) =" || true
    else
      echo "not installed"
    fi
    exit 0 ;;
  --uninstall)
    launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
    rm -f "$PLIST"
    echo "Uninstalled. Inbox Butler will no longer start at login."
    exit 0 ;;
  "") ;;
  *) echo "Unknown option: $1" >&2; exit 1 ;;
esac

# launchd starts programs with a bare PATH, so we write the full path to uv into the plist.
UV="$(command -v uv)" || { echo "uv not found on PATH" >&2; exit 1; }

mkdir -p "$HOME/Library/LaunchAgents" "$HOME/Library/Logs"
cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>             <string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>$UV</string> <string>run</string> <string>python</string>
    <string>-m</string> <string>butler.bot</string>
  </array>
  <key>WorkingDirectory</key>  <string>$PROJECT_DIR</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PYTHONUNBUFFERED</key> <string>1</string>
  </dict>
  <key>RunAtLoad</key>         <true/>   <!-- start at login -->
  <key>KeepAlive</key>         <true/>   <!-- restart if it stops or crashes -->
  <key>ThrottleInterval</key>  <integer>30</integer>  <!-- wait 30s between restarts -->
  <key>StandardOutPath</key>   <string>$LOG</string>
  <key>StandardErrorPath</key> <string>$LOG</string>
</dict>
</plist>
EOF

# Reload so code changes take effect: stop the old copy (if any), then start the new one.
launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
launchctl bootstrap "$DOMAIN" "$PLIST"
echo "Installed and started. Check with: ./scripts/install_launchd.sh --status"
echo "Logs: $LOG"
