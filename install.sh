#!/usr/bin/env bash
# Installs the widget for the current user as a systemd user service that starts with the
# desktop session. No sudo, no logout: the icon appears as soon as this finishes.
#   ./install.sh             install or update, then (re)start it
#   ./install.sh --uninstall stop it and remove the installed files
set -euo pipefail

APP=claude-usage-widget
DEST="${XDG_DATA_HOME:-$HOME/.local/share}/$APP"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
UNIT="$UNIT_DIR/$APP.service"
[[ "$DEST" == /* ]] || { echo "XDG_DATA_HOME must be an absolute path." >&2; exit 1; }
SRC="$(cd "$(dirname "$0")" && pwd)/src/claude_usage_widget.py"

if [[ "${1:-}" == "--uninstall" ]]; then
    systemctl --user disable --now "$APP.service" 2>/dev/null || true
    rm -f "$UNIT"
    rm -rf "$DEST"
    systemctl --user daemon-reload
    echo "Removed $APP."
    exit 0
fi

python3 -c 'import gi, cairo; from gi.repository import Gio, GLib' 2>/dev/null || {
    echo "Needs python3-gi and python3-cairo (sudo apt install python3-gi python3-cairo)." >&2
    exit 1
}

mkdir -p "$DEST" "$UNIT_DIR"
install -m 755 "$SRC" "$DEST/$APP.py"

cat > "$UNIT" <<EOF
[Unit]
Description=Claude usage tray widget
PartOf=graphical-session.target
After=graphical-session.target

[Service]
ExecStart=/usr/bin/env python3 "${DEST//%/%%}/$APP.py"
Restart=on-failure
RestartSec=10
NoNewPrivileges=yes
PrivateTmp=yes

[Install]
WantedBy=graphical-session.target
EOF

systemctl --user daemon-reload
systemctl --user enable "$APP.service" >/dev/null
systemctl --user restart "$APP.service"
echo "Installed $APP; it is running and will start with every desktop session."
