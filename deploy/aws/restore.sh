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

cleanup() {
    [ "${KEEP:-0}" = 1 ] && { echo "kept stack $clone and its volume"; return; }
    if stack_exists "$clone"; then
        local instance
        instance=$(stack_output "$clone" InstanceId)
        if [[ $instance == i-* ]]; then
            aws ec2 modify-instance-attribute --instance-id "$instance" --no-disable-api-termination
        fi
        aws cloudformation delete-stack --stack-name "$clone"
        aws cloudformation wait stack-delete-complete --stack-name "$clone"
    fi
    local volume left
    left=$(data_volume "$clone")
    for volume in $left; do
        aws ec2 wait volume-available --volume-ids "$volume"
        aws ec2 delete-volume --volume-id "$volume"
    done
}
trap cleanup EXIT

create_or_update_stack "$clone"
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
