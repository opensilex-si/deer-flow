#!/usr/bin/env bash
# Acceptance checks that run on the host, as root. accept.sh calls them.
#
#   checks.sh chat | sandbox | guard | models | register | ingress | admin | resume
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"

gateway_python() { # script-name args...
    local script=$1
    shift
    docker exec -i -w /app/backend -e PYTHONPATH=. deer-flow-gateway .venv/bin/python - "$@" <"$REPO/deploy/aws/host/$script"
}

address() { # container
    docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}' "$1" | awk '{print $1}'
}

case ${1:?usage: checks.sh chat|sandbox|guard|models|register|ingress|admin|resume} in
chat) gateway_python check_chat.py ;;
models) gateway_python check_models.py ;;
register) python3 "$REPO/deploy/aws/host/check_register.py" "http://$(address deer-flow-nginx):2026" /data/deer-flow/data/deerflow.db ;;
ingress)
    parameter() {
        aws ssm get-parameter --region us-east-1 --name "/deerflow/$1" --query Parameter.Value --output text
    }
    host=$(parameter hostname)
    team=$(parameter access-team)
    audience=$(parameter access-aud)
    python3 "$REPO/deploy/aws/host/check_ingress.py" /run/cloudflared/config.yml "$host" "$team" "$audience"
    systemctl is-active deerflow-cloudflared
    echo "ok: the connector requires the Access token of this application"
    ;;
sandbox)
    targets="http://$(address deer-flow-nginx):2026/ http://$(address deer-flow-gateway):8001/health http://$(address deer-flow-redis):6379/ http://169.254.169.254/latest/meta-data/"
    # shellcheck disable=SC2086
    gateway_python check_sandbox.py $targets
    # Positive control: without it a broken wget would look like a closed route.
    docker exec deer-flow-nginx wget -q -T 5 -O /dev/null http://localhost:2026/health ||
        { echo "FAIL: the metadata probe does not work in the nginx container" >&2; exit 1; }
    if docker exec deer-flow-nginx wget -q -T 5 -O /dev/null http://169.254.169.254/latest/meta-data/ 2>/tmp/probe ||
        grep -q 'HTTP/' /tmp/probe; then
        echo "FAIL: the nginx container reaches instance metadata" >&2
        exit 1
    fi
    echo "ok: metadata is closed to the nginx container"
    ;;
guard)
    work=$(mktemp -d)
    trap 'umount "$work/volume" 2>/dev/null || true; rm -rf "$work"' EXIT
    refuses() { # label expected-message data-dir
        local message
        if message=$(DATA_DIR="$3" WAIT_ATTEMPTS=1 bash "$REPO/deploy/aws/host/start-guard.sh" 2>&1); then
            echo "FAIL: the guard accepts $1" >&2
            exit 1
        fi
        grep -qF -- "$2" <<<"$message" || { echo "FAIL: $1 refused for another reason: $message" >&2; exit 1; }
        echo "ok: the guard refuses $1"
    }
    mkdir -p "$work/plain" "$work/volume"
    refuses "an unmounted directory" "is not a mounted volume" "$work/plain"
    mount -t tmpfs tmpfs "$work/volume"
    mkdir -p "$work/volume/config" "$work/volume/deer-flow/data"
    touch "$work/volume/config/.deerflow-data" "$work/volume/deer-flow/data/deerflow.db"
    refuses "an empty database" "missing or empty" "$work/volume"
    python3 -c 'import sqlite3, sys; sqlite3.connect(sys.argv[1]).execute("create table users (system_role text)")' \
        "$work/volume/deer-flow/data/deerflow.db"
    refuses "a database with no admin" "no admin account" "$work/volume"
    ;;
admin)
    python3 -c 'import sqlite3; [print(row[0]) for row in sqlite3.connect("file:/data/deer-flow/data/deerflow.db?mode=ro", uri=True).execute("select email from users where system_role = \"admin\" order by email")]'
    ;;
resume)
    # After a boot. An active connector has passed the start guard.
    systemctl is-active --quiet deerflow-metadata-firewall || { echo "FAIL: the metadata firewall unit is not active" >&2; exit 1; }
    iptables -C DOCKER-USER -d 169.254.169.254/32 -j DEERFLOW-METADATA || { echo "FAIL: the metadata rule is missing" >&2; exit 1; }
    echo "ok: metadata firewall"
    # A resize stops Docker without a restart if the stack update then fails.
    systemctl start docker
    # A disabled connector was closed on purpose, by an update. Leave it closed.
    if ! systemctl is-enabled --quiet deerflow-cloudflared; then
        echo "the connector is not enabled; the site stays closed (deploy.sh connector opens it)"
        exit 0
    fi
    systemctl start deerflow-cloudflared
    systemctl is-active --quiet deerflow-cloudflared || { echo "FAIL: the connector is not running" >&2; exit 1; }
    echo "ok: the start guard passed and the connector is running"
    ;;
*)
    echo "unknown check: $1" >&2
    exit 1
    ;;
esac
