#!/usr/bin/env bash
# Refuse to start the connector unless the data volume, the admin account and the
# Access token check are all in place. Without an admin, the first visitor could
# create one.
set -euo pipefail

DATA_DIR=${DATA_DIR:-/data}
# `localhost`, because nginx redirects a GET for 127.0.0.1.
ORIGIN=${ORIGIN:-http://localhost:2026}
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

export AWS_DEFAULT_REGION=${AWS_DEFAULT_REGION:-us-east-1}
parameter() {
    aws ssm get-parameter --name "/deerflow/$1" --query Parameter.Value --output text
}
hostname=$(parameter hostname)
team=$(parameter access-team)
audience=$(parameter access-aud)
python3 "$(dirname "${BASH_SOURCE[0]}")/check_ingress.py" "$TUNNEL_CONFIG" "$hostname" "$team" "$audience" ||
    refuse "the connector config does not require an Access token"
