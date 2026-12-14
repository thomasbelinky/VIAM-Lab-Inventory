#!/usr/bin/env bash
# Install Lab Inventory as a background service (Debian/Ubuntu). Run inside the repo:
#   bash install-linux-service.sh
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
USER_NAME="${SUDO_USER:-$(whoami)}"
PY="$(command -v python3 || true)"
PORT=8081
[ -n "$PY" ] || { echo "python3 is missing. Run: sudo apt install -y python3"; exit 1; }
[ -f "$DIR/config.json" ] || { echo "config.json not found in $DIR (copy config.example.json and fill it in)"; exit 1; }

# 8081 must be free, unless it is this service already running (re-running the installer is fine).
if ss -ltn 2>/dev/null | awk '{print $4}' | grep -qE "[:.]$PORT\$" && ! systemctl is-active --quiet lab-inventory; then
  echo "Port $PORT is already in use by something else. Check with: sudo ss -ltnp | grep $PORT"
  exit 1
fi

sudo tee /etc/systemd/system/lab-inventory.service >/dev/null <<UNIT
[Unit]
Description=Lab Inventory
After=network-online.target
Wants=network-online.target

[Service]
WorkingDirectory=$DIR
ExecStart=$PY $DIR/server.py --config $DIR/config.json --port $PORT
EnvironmentFile=-$DIR/.env
Restart=always
RestartSec=5
User=$USER_NAME

[Install]
WantedBy=multi-user.target
UNIT

sudo systemctl daemon-reload
sudo systemctl enable --now lab-inventory
sleep 3
systemctl --no-pager --lines=5 status lab-inventory || true
echo "Open: http://$(hostname -I | awk '{print $1}'):$PORT"
