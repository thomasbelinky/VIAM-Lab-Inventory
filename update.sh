#!/usr/bin/env bash
# On the Meerkat: pull the latest code and restart. Data and config are not in git, so never touched.
set -euo pipefail
cd "$(dirname "$0")"
before=$(git rev-parse --short HEAD)
git pull --ff-only
after=$(git rev-parse --short HEAD)
if [ "$before" = "$after" ]; then
  echo "Already up to date ($after)."
else
  git --no-pager log --oneline "$before..$after"
  sudo systemctl restart lab-inventory
  sleep 2
  systemctl is-active --quiet lab-inventory && echo "Updated $before -> $after: $(grep -m1 'VERSION =' server.py)" \
    || { echo "Failed to start - see: journalctl -u lab-inventory -n 50"; exit 1; }
fi
