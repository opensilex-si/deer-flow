#!/usr/bin/env bash
# Take a snapshot that restore.sh can verify. Records what to expect in
# ~/.deerflow-deploy/<snapshot-id>.expect on this computer.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=deploy/aws/lib.sh
. "$HERE/lib.sh"

instance=$(stack_output "$STACK" InstanceId)
volume=$(data_volume "$STACK")
[ -n "$volume" ] || die "there is no data volume"
result=$(run_on_host "$instance" "set -euo pipefail
docker exec -i -w /app/backend -e PYTHONPATH=. deer-flow-gateway .venv/bin/python - write </opt/deer-flow/deploy/aws/host/restore_marker.py
bash /opt/deer-flow/deploy/aws/host/checks.sh admin | sed 's/^/ADMIN /'
sync")
sha=$(tr -d '\r' <<<"$result" | sed -n 's/^SHA //p')
admins=$(tr -d '\r' <<<"$result" | sed -n 's/^ADMIN //p' | paste -sd, -)
[ -n "$sha" ] && [ -n "$admins" ] || die "could not record the marker and the admin; create the admin first"
snapshot=$(snapshot_data_volume "$volume" "deerflow backup")
mkdir -p "$HOME/.deerflow-deploy"
printf '%s\n%s\n' "$sha" "$admins" >"$HOME/.deerflow-deploy/$snapshot.expect"
echo "snapshot $snapshot"
