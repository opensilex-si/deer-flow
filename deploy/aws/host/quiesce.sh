#!/usr/bin/env bash
# Close the site and stop the stack before an update or rollback. Run as root.
# Refuses while a run is active unless DROP_RUNS=1. With PAUSE=1 the connector
# stays enabled and the containers stay, so that both come back on the next boot.
set -euo pipefail

REPO=${REPO:-/opt/deer-flow}
database=/data/deer-flow/data/deerflow.db

if systemctl cat deerflow-cloudflared >/dev/null 2>&1; then
    if [ "${PAUSE:-0}" = "1" ]; then
        systemctl stop deerflow-cloudflared
    else
        systemctl disable --now deerflow-cloudflared
    fi
fi
if [ -s "$database" ]; then
    active=$(python3 -c 'import sqlite3, sys; print(sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True).execute("select count(*) from runs where status in (\"pending\", \"running\")").fetchone()[0])' "$database")
    if [ "$active" != "0" ] && [ "${DROP_RUNS:-0}" != "1" ]; then
        echo "$active run(s) still active. The connector is off. Wait, or set DROP_RUNS=1 to lose them." >&2
        exit 1
    fi
fi
[ "${PAUSE:-0}" != "1" ] || exit 0
# A first setup that failed half way has no stack to stop.
if command -v docker >/dev/null && [ -f /data/config/config.yaml ]; then
    export REPO
    bash "$REPO/deploy/aws/host/compose.sh" down
fi
