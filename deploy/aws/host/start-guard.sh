#!/usr/bin/env bash
# Refuse to start the connector unless the data volume, the admin account and the
# Access token check are all in place. Without an admin, the first visitor could
# create one.
set -euo pipefail

DATA_DIR=${DATA_DIR:-/data}
ORIGIN=${ORIGIN:-http://127.0.0.1:2026}
TUNNEL_CONFIG=${TUNNEL_CONFIG:-/run/cloudflared/config.yml}
WAIT_ATTEMPTS=${WAIT_ATTEMPTS:-60}

refuse() {
    echo "start guard: $*" >&2
    exit 1
}

mountpoint -q "$DATA_DIR" || refuse "$DATA_DIR is not a mounted volume"
[ -f "$DATA_DIR/config/.deerflow-data" ] || refuse "$DATA_DIR has no DeerFlow marker file"

database="$DATA_DIR/deer-flow/data/deerflow.db"
[ -s "$database" ] || refuse "the database is missing or empty"
admins=$(python3 - "$database" <<'PY'
import sqlite3, sys

try:
    db = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
    print(db.execute("select count(*) from users where system_role = 'admin'").fetchone()[0])
except sqlite3.Error:
    print(0)
PY
)
[ "$admins" -ge 1 ] || refuse "the database has no admin account"

status=""
for _ in $(seq "$WAIT_ATTEMPTS"); do
    status=$(curl -fsS --max-time 5 "$ORIGIN/api/v1/auth/setup-status" 2>/dev/null) && break
    sleep 5
done
[ -n "$status" ] || refuse "the app does not answer on $ORIGIN"
printf '%s' "$status" | python3 -c 'import json,sys; sys.exit(0 if json.load(sys.stdin).get("needs_setup") is False else 1)' ||
    refuse "the app still asks for first-time setup"

python3 - "$TUNNEL_CONFIG" <<'PY' || refuse "the connector config does not require an Access token"
import sys, yaml

config = yaml.safe_load(open(sys.argv[1], encoding="utf-8"))
rules = [rule for rule in config["ingress"] if "hostname" in rule]
ok = bool(rules)
for rule in rules:
    access = rule.get("originRequest", {}).get("access", {})
    tags = access.get("audTag") or []
    ok = ok and access.get("required") is True and bool(access.get("teamName")) and len(tags) == 1 and bool(tags[0])
sys.exit(0 if ok else 1)
PY
