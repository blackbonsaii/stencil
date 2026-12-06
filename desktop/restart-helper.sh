#!/bin/sh
# Restart the background printer helper (after an update). Safe to run when it isn't running.
PIDF="${XDG_STATE_HOME:-$HOME/.local/state}/stencil/helper.pid"
if [ -f "$PIDF" ]; then kill "$(cat "$PIDF")" 2>/dev/null; sleep 1; fi
setsid nohup python3 -I "$(dirname "$(readlink -f "$0")")/stencil_server.py" --no-browser >/dev/null 2>&1 < /dev/null &
sleep 1.5
curl -s -m 3 http://localhost:8088/api/usb >/dev/null && echo "helper running" || echo "helper did not start"
