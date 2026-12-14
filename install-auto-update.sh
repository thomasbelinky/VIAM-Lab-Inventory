#!/usr/bin/env bash
# Optional: check GitHub every 5 minutes and update automatically. Run inside the repo:
#   bash install-auto-update.sh          (remove with: bash install-auto-update.sh --remove)
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"

if [ "${1:-}" = "--remove" ]; then
  sudo systemctl disable --now lab-inventory-update.timer 2>/dev/null || true
  sudo rm -f /etc/systemd/system/lab-inventory-update.service /etc/systemd/system/lab-inventory-update.timer
  sudo systemctl daemon-reload
  echo "Auto-update removed."
  exit 0
fi

sudo tee /etc/systemd/system/lab-inventory-update.service >/dev/null <<UNIT
[Unit]
Description=Lab Inventory auto-update
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/bin/env bash $DIR/auto-update.sh
UNIT

sudo tee /etc/systemd/system/lab-inventory-update.timer >/dev/null <<UNIT
[Unit]
Description=Check GitHub for Lab Inventory updates every 5 minutes

[Timer]
OnBootSec=2min
OnUnitActiveSec=5min

[Install]
WantedBy=timers.target
UNIT

sudo systemctl daemon-reload
sudo systemctl enable --now lab-inventory-update.timer
systemctl --no-pager list-timers lab-inventory-update.timer || true
echo "Logs: journalctl -u lab-inventory-update -n 20"
