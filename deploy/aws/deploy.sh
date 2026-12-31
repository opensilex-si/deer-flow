#!/usr/bin/env bash
# Deploy or update DeerFlow. Safe to run twice.
#
#   deploy.sh                          create the host, or update it to $REF
#   deploy.sh connector                install the Tunnel connector (after the admin exists)
#   deploy.sh rollback <snapshot-id>   restore the data volume and deploy $REF
#   deploy.sh resize <instance-type>   change the instance type; code and data stay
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
resize) type=${2:?usage: deploy.sh resize <instance-type>} ;;
*) die "usage: deploy.sh [connector | rollback <snapshot-id> | resize <instance-type>]" ;;
esac

if [ "$command_name" = "connector" ]; then
    instance=$(stack_output "$STACK" InstanceId)
    run_on_host "$instance" "bash /opt/deer-flow/deploy/aws/host/install-connector.sh"
    exit 0
fi

# Start what a stop or a restart should have brought back, and check it.
confirm_host() { # instance-id
    aws ec2 wait instance-status-ok --instance-ids "$1"
    wait_for_ssm "$1"
    run_on_host "$1" "bash /opt/deer-flow/deploy/aws/host/checks.sh resume"
}

# A resize keeps the template and every other parameter, so that nothing but the
# type can change. It drains, snapshots, changes and reopens.
if [ "$command_name" = "resize" ]; then
    require_session_plugin
    instance=$(stack_output "$STACK" InstanceId)
    facts=$(aws ec2 describe-instances --instance-ids "$instance" --output text \
        --query 'Reservations[0].Instances[0].[State.Name, RootDeviceType, Architecture, InstanceType]')
    read -r state root architecture current <<<"$facts"
    [ "$state" = running ] || die "the instance is $state; resize a running instance (pause.sh resume starts it)"
    if [ "$current" = "$type" ]; then
        confirm_host "$instance"
        echo "$instance is already $type"
        exit 0
    fi
    [ "$root" = ebs ] || die "the root volume is not on EBS; a new type would replace the instance"
    supported=$(aws ec2 describe-instance-types --instance-types "$type" \
        --query 'InstanceTypes[0].ProcessorInfo.SupportedArchitectures' --output text)
    grep -qw -- "$architecture" <<<"$supported" || die "$type does not run $architecture; not resizing"
    parameters=()
    for key in VpcId SubnetId AmiId InstanceProfileName; do
        parameters+=("ParameterKey=$key,UsePreviousValue=true")
    done
    plan_change "$STACK" --use-previous-template --tags 'Key=app,Value=deerflow' \
        --parameters "${parameters[@]}" "ParameterKey=InstanceType,ParameterValue=$type"
    [ "$PLAN" != none ] || die "the stack already asks for $type, but the instance is $current; check the stack"
    volume=$(data_volume "$STACK")
    [ -n "$volume" ] || die "there is no data volume"
    wait_for_ssm "$instance"
    # The connector stays enabled and the containers stay, so both return after
    # the restart. Docker stops so that the snapshot is of a closed database.
    run_on_host "$instance" "set -e
PAUSE=1 DROP_RUNS=${DROP_RUNS:-0} bash /opt/deer-flow/deploy/aws/host/quiesce.sh
systemctl stop docker.socket docker
sync"
    before=$(snapshot_data_volume "$volume" "deerflow before resize to $type")
    echo "snapshot before the resize: $before"
    apply_stack "$STACK"
    confirm_host "$instance"
    echo "resized $instance from $current to $type"
    exit 0
fi

require_ref
if [ "$command_name" = "rollback" ]; then
    state=$(aws ec2 describe-snapshots --snapshot-ids "$snapshot" --query 'Snapshots[0].State' --output text)
    [ "$state" = completed ] || die "snapshot $snapshot is $state"
fi

# Plan first: an update that would replace the instance is refused while the
# site is still open.
plan_stack "$STACK"

# An update closes the site and saves the data before the stack changes. A first
# setup has nothing to stop yet.
existed=0
if [ "$PLAN" != create ]; then
    existed=1
    instance=$(stack_output "$STACK" InstanceId)
    wait_for_ssm "$instance"
    state=$(run_on_host "$instance" "set -e
[ -f /opt/deer-flow/deploy/aws/host/quiesce.sh ] || exit 0
git -C /opt/deer-flow fetch -q origin
git -C /opt/deer-flow cat-file -e '$REF^{commit}'
echo installed")
    if grep -q '^installed' <<<"$state"; then
        run_on_host "$instance" "DROP_RUNS=${DROP_RUNS:-0} bash /opt/deer-flow/deploy/aws/host/quiesce.sh"
        volume=$(data_volume "$STACK")
        if [ -n "$volume" ]; then
            before=$(snapshot_data_volume "$volume" "deerflow before $REF")
            echo "snapshot before the change: $before"
        fi
    fi
fi

apply_stack "$STACK"
instance=$(stack_output "$STACK" InstanceId)
wait_for_ssm "$instance"

if [ "$command_name" = "rollback" ]; then
    volume=$(data_volume "$STACK")
    restored=""
    [ -z "$volume" ] || restored=$(volume_tag "$volume" deerflow-source)
    if [ "$restored" = "$snapshot" ] && [ "${FRESH:-0}" != 1 ]; then
        # An earlier attempt at this rollback made it.
        echo "using $volume, already restored from $snapshot (FRESH=1 restores it again)"
    elif [ -n "$volume" ]; then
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
