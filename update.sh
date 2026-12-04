#!/bin/bash
# update.sh - pull the latest code and restart the manager when it changed.
#
# Hourly from cron:
#   0 * * * * /bin/bash /path/to/DistributedEncodes/update.sh >> /tmp/update.log 2>&1
#
# The manager can also do this by itself (MANAGER_AUTO_UPDATE in config.py),
# and then tests a new version before it restarts into it. Use one or the other.

# Navigate to the project directory (directory of this script)
cd "$(dirname "$0")" || exit 1

# cron has no login session: without this, "systemctl --user" cannot reach the
# user's systemd and the restart below would be skipped.
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"

BRANCH=$(git rev-parse --abbrev-ref HEAD)
if ! git fetch origin "$BRANCH"; then
    echo "[$(date)] git fetch failed."
    exit 1
fi

BEFORE=$(git rev-parse HEAD)
REMOTE=$(git rev-parse "origin/$BRANCH")
if [ "$BEFORE" = "$REMOTE" ]; then
    echo "[$(date)] No updates available."
    exit 0
fi

echo "[$(date)] Update found. Pulling changes..."
if ! git pull --ff-only origin "$BRANCH"; then
    echo "[$(date)] git pull failed (local changes or commits?). Nothing was restarted."
    exit 1
fi

# Only a pull that really moved the code needs new packages and a restart
# (a clone with local commits differs from origin every time).
AFTER=$(git rev-parse HEAD)
if [ "$AFTER" = "$BEFORE" ]; then
    echo "[$(date)] Nothing new to install."
    exit 0
fi

# Install/Update dependencies
if [ -f requirements.txt ]; then
    pip3 install -q -r requirements.txt
fi

# Restart the service: a user unit first, then a system unit.
if systemctl --user is-active --quiet distributed-encodes.service 2>/dev/null; then
    systemctl --user restart distributed-encodes.service
    echo "[$(date)] Service restarted."
elif systemctl is-active --quiet distributed-encodes.service 2>/dev/null; then
    if sudo -n systemctl restart distributed-encodes.service 2>/dev/null; then
        echo "[$(date)] Service restarted."
    else
        echo "[$(date)] New code pulled, but restarting the system service needs root. Restart it manually."
    fi
else
    echo "[$(date)] New code pulled. No distributed-encodes.service is running: restart the manager"
    echo "         manually (with MANAGER_AUTO_UPDATE on it restarts itself within 5 minutes)."
fi
