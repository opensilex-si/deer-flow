#!/usr/bin/env bash
# Delete the stack and the data volume after a final snapshot. Snapshots stay.
# It also works when the stack is already gone and the volume is left.
# Run with CONFIRM=deerflow.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=deploy/aws/lib.sh
. "$HERE/lib.sh"

[ "${CONFIRM:-}" = "$STACK" ] || die "this deletes $STACK; run with CONFIRM=$STACK"
state=$(stack_state "$STACK")
volume=$(data_volume "$STACK")
if [ -n "$volume" ]; then
    if [ "$state" != absent ]; then
        instance=$(stack_output "$STACK" InstanceId)
        # A setup that failed before the checkout left nothing to stop.
        # set -e, or a refused quiesce would be hidden by the status of sync.
        run_on_host "$instance" "set -e
q=/opt/deer-flow/deploy/aws/host/quiesce.sh
[ ! -f \$q ] || DROP_RUNS=${DROP_RUNS:-0} bash \$q
sync"
    fi
    # Assigned first: `set -e` ignores a failure inside an argument to echo.
    snapshot=$(snapshot_data_volume "$volume" "deerflow final")
    echo "final snapshot $snapshot"
fi
[ "$state" = absent ] || delete_stack "$STACK"
if [ -n "$volume" ]; then
    delete_volume "$volume" "$snapshot"
    echo "stack and data volume $volume deleted."
else
    echo "stack deleted; there was no data volume."
fi
echo "Replaced volumes from rollbacks stay. Now remove the DNS record, Tunnel and Access application."
