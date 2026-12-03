#!/bin/bash

# Dev Factory Restart Script
# Usage: ./restart.sh

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

echo "Restarting Dev Factory..."

# stop.sh blocks until the old process is fully gone AND port 8888 is released,
# so start.sh below never races a still-shutting-down old process for the port.
# (The previous fixed `sleep 1` was too short whenever the async lifespan
# shutdown held the port longer under load.)
if ! "$SCRIPT_DIR/stop.sh"; then
    echo "Stop did not fully release port 8888; aborting restart to avoid a port race."
    exit 1
fi

# Start
"$SCRIPT_DIR/start.sh"
