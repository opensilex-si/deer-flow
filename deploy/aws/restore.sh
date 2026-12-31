#!/usr/bin/env bash
# Restore test: a second instance with a volume made from the snapshot and no
# connector, so nothing outside can reach it. Deletes both afterwards, unless
# KEEP=1.
#
#   restore.sh <snapshot-id>
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=deploy/aws/lib.sh
. "$HERE/lib.sh"

snapshot=${1:?usage: restore.sh <snapshot-id>}
expect="$HOME/.deerflow-deploy/$snapshot.expect"
[ -f "$expect" ] || die "no $expect; only snapshots from backup.sh can be verified"
{ read -r sha && read -r admins; } <"$expect"
[[ $sha =~ ^[0-9a-f]{64}$ ]] || die "bad checksum in $expect"
clone="$STACK-restore"

# A clone left by an earlier run is not this run's to change or delete.
state=$(stack_state "$clone")
left=$(data_volume "$clone")
[ "$state" = absent ] && [ -z "$left" ] ||
    die "stack $clone or its volume already exists; remove it with: STACK=$clone CONFIRM=$clone teardown.sh"

RUN_RECORD=$(mktemp)
cleanup() {
    [ "${KEEP:-0}" = 1 ] && { echo "kept stack $clone and its volume"; return; }
    if grep -qx "stack $clone" "$RUN_RECORD"; then delete_stack "$clone"; fi
    local volume
    # shellcheck disable=SC2013 # volume ids have no spaces
    for volume in $(sed -n 's/^volume //p' "$RUN_RECORD"); do
        delete_volume "$volume"
    done
    rm -f "$RUN_RECORD"
}
trap cleanup EXIT

require_ref
plan_stack "$clone"
apply_stack "$clone"
instance=$(stack_output "$clone" InstanceId)
wait_for_ssm "$instance"
volume=$(ensure_data_volume "$clone" "$instance" "$snapshot")
setup_host "$instance" "$volume"
result=$(run_on_host "$instance" "set -euo pipefail
command -v cloudflared && { echo 'FAIL: the clone has a connector' >&2; exit 1; }
docker exec -i -w /app/backend -e PYTHONPATH=. deer-flow-gateway .venv/bin/python - verify $sha </opt/deer-flow/deploy/aws/host/restore_marker.py
bash /opt/deer-flow/deploy/aws/host/checks.sh admin | sed 's/^/ADMIN /'")
echo "$result"
found=$(tr -d '\r' <<<"$result" | sed -n 's/^ADMIN //p' | paste -sd, -)
[ "$found" = "$admins" ] || die "FAIL: the admin accounts differ"
echo "ok: snapshot $snapshot restores"
