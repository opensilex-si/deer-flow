#!/usr/bin/env bash
# Deploy or update DeerFlow. Safe to run twice.
#
#   deploy.sh                          create the host, or update it to $REF
#   deploy.sh connector                install the Tunnel connector (after the admin exists)
#   deploy.sh rollback <snapshot-id>   restore the data volume and deploy $REF
#
# An update closes the site, snapshots the data volume, deploys, and reopens.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=deploy/aws/lib.sh
. "$HERE/lib.sh"

command_name=${1:-up}
case $command_name in
up | connector) ;;
rollback) snapshot=${2:?usage: deploy.sh rollback <snapshot-id>} ;;
*) die "usage: deploy.sh [connector | rollback <snapshot-id>]" ;;
esac

if [ "$command_name" = "connector" ]; then
    instance=$(stack_output "$STACK" InstanceId)
    run_on_host "$instance" "bash /opt/deer-flow/deploy/aws/host/install-connector.sh"
    exit 0
fi

: "${REPO_URL:?set REPO_URL}"
: "${REF:?set REF}"
existed=0
stack_exists "$STACK" && existed=1
create_or_update_stack "$STACK"
instance=$(stack_output "$STACK" InstanceId)
wait_for_ssm "$instance"
volume=$(data_volume "$STACK")

# An update closes the site first. A first setup has nothing to stop yet.
if [ "$existed" = 1 ] && [ -n "$volume" ]; then
    state=$(run_on_host "$instance" "[ -f /opt/deer-flow/deploy/aws/host/quiesce.sh ] && echo installed || true")
    if grep -q '^installed' <<<"$state"; then
        run_on_host "$instance" "DROP_RUNS=${DROP_RUNS:-0} bash /opt/deer-flow/deploy/aws/host/quiesce.sh"
        before=$(snapshot_data_volume "$volume" "deerflow before $REF")
        echo "snapshot before the change: $before"
    fi
fi

if [ "$command_name" = "rollback" ]; then
    # Each step is skipped if an earlier attempt already did it.
    if [ -n "$volume" ]; then
        run_on_host "$instance" "set -e
systemctl stop docker.socket docker 2>/dev/null || true
! mountpoint -q /data || umount /data
sed -i '\\| /data |d' /etc/fstab"
        attached=$(aws ec2 describe-volumes --volume-ids "$volume" --query 'Volumes[0].Attachments[0].InstanceId' --output text)
        if [ "$attached" != None ]; then
            aws ec2 detach-volume --volume-id "$volume" >/dev/null
            aws ec2 wait volume-available --volume-ids "$volume"
        fi
        # Keep the old volume under another tag until the owner removes it.
        aws ec2 create-tags --resources "$volume" --tags "Key=deerflow-data,Value=replaced-$STACK"
        echo "kept the replaced volume $volume"
    fi
    ensure_data_volume "$STACK" "$instance" "$snapshot" >/dev/null
fi

volume=$(ensure_data_volume "$STACK" "$instance")
setup_host "$instance" "$volume"
if [ "$existed" = 1 ]; then
    echo "the site is closed; run accept.sh host, then '$0 connector' to reopen it"
fi
echo "deployed $REF on $instance"
