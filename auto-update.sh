#!/usr/bin/env bash
# Run by lab-inventory-update.timer every 5 minutes: if GitHub has new commits, pull them and
# restart. If the service doesn't come back up, roll back to the previous commit and restart again.
# (Written fresh for this repo - diff it against Printer Hub's auto-update.sh before relying on it.)
set -uo pipefail
cd "$(dirname "$0")"
PORT="${LAB_INVENTORY_PORT:-8081}"
OWNER="$(stat -c %U .)"

# The timer runs as root (it has to restart the service); git still runs as the repo's owner.
g() { if [ "$(id -u)" = 0 ] && [ "$OWNER" != "root" ]; then runuser -u "$OWNER" -- git "$@"; else git "$@"; fi; }
restart() { if [ "$(id -u)" = 0 ]; then systemctl restart lab-inventory; else sudo systemctl restart lab-inventory; fi; }

# Any HTTP answer at all (even 401 when a password is set) means the server is up.
is_up() {
  for _ in 1 2 3 4 5 6 7 8 9 10; do
    python3 - "$PORT" <<'PY' && return 0
import sys, urllib.request, urllib.error
try:
    urllib.request.urlopen(f"http://127.0.0.1:{sys.argv[1]}/api/version", timeout=3)
except urllib.error.HTTPError:
    pass
except Exception:
    sys.exit(1)
PY
    sleep 1
  done
  return 1
}

g fetch --quiet origin || { echo "git fetch failed; will try again next run"; exit 0; }
local_sha="$(g rev-parse HEAD)"
remote_sha="$(g rev-parse '@{u}')"
[ "$local_sha" = "$remote_sha" ] && exit 0

# If this exact commit already failed to start, don't bounce the service every 5 minutes:
# wait until something new is pushed.
if [ -f .auto-update-failed ] && [ "$(cat .auto-update-failed)" = "$remote_sha" ]; then
  exit 0
fi

echo "Updating $(g rev-parse --short HEAD) -> $(g rev-parse --short '@{u}')"
if ! g pull --ff-only --quiet; then
  echo "Pull was not a fast-forward; leaving things as they are."
  exit 1
fi
restart
if is_up; then
  rm -f .auto-update-failed
  echo "Now running $(grep -m1 'VERSION =' server.py)"
else
  echo "New version did not start; rolling back to ${local_sha:0:7}"
  g reset --hard "$local_sha"
  echo "$remote_sha" > .auto-update-failed
  restart
  is_up && echo "Rolled back and running." || echo "Rollback also failed - see: journalctl -u lab-inventory -n 50"
  exit 1
fi
