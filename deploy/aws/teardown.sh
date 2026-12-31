#!/usr/bin/env bash
# Delete the stack and the data volume after a final snapshot. Snapshots stay.
# Run with CONFIRM=deerflow.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=deploy/aws/lib.sh
. "$HERE/lib.sh"

[ "${CONFIRM:-}" = "$STACK" ] || die "this deletes $STACK; run with CONFIRM=$STACK"
if stack_exists "$STACK"; then
    instance=$(stack_output "$STACK" InstanceId)
    volume=$(data_volume "$STACK")
    if [ -n "$volume" ]; then
        run_on_host "$instance" "DROP_RUNS=${DROP_RUNS:-0} bash /opt/deer-flow/deploy/aws/host/quiesce.sh && sync"
        # Assigned first: `set -e` ignores a failure inside an argument to echo.
        snapshot=$(snapshot_data_volume "$volume" "deerflow final")
        echo "final snapshot $snapshot"
    fi
    aws ec2 modify-instance-attribute --instance-id "$instance" --no-disable-api-termination
    aws cloudformation delete-stack --stack-name "$STACK"
    aws cloudformation wait stack-delete-complete --stack-name "$STACK"
fi
left=$(data_volume "$STACK")
for volume in $left; do
    aws ec2 wait volume-available --volume-ids "$volume"
    aws ec2 delete-volume --volume-id "$volume"
done
echo "stack and data volume deleted. Now remove the DNS record, Tunnel and Access application."
