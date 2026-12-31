#!/usr/bin/env bash
# Stop the instance to stop its hourly cost, or start it again. Safe to run twice.
#
#   pause.sh          close the site, refuse while a run is active, stop the instance
#   pause.sh resume   start it, confirm the firewall and the connector, reopen
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=deploy/aws/lib.sh
. "$HERE/lib.sh"

command_name=${1:-pause}
case $command_name in
pause | resume) ;;
*) die "usage: pause.sh [resume]" ;;
esac

require_session_plugin
instance=$(stack_output "$STACK" InstanceId)
state=$(aws ec2 describe-instances --instance-ids "$instance" --query 'Reservations[0].Instances[0].State.Name' --output text)

if [ "$command_name" = "pause" ]; then
    if [ "$state" != "stopped" ]; then
        [ "$state" = "running" ] || die "the instance is $state; wait and run this again"
        run_on_host "$instance" "PAUSE=1 DROP_RUNS=${DROP_RUNS:-0} bash /opt/deer-flow/deploy/aws/host/quiesce.sh && sync"
        aws ec2 stop-instances --instance-ids "$instance" >/dev/null
        aws ec2 wait instance-stopped --instance-ids "$instance"
    fi
    echo "paused: $instance is stopped"
else
    [ "$state" != "stopping" ] || die "the instance is still stopping; wait and run this again"
    aws ec2 start-instances --instance-ids "$instance" >/dev/null
    aws ec2 wait instance-status-ok --instance-ids "$instance"
    wait_for_ssm "$instance"
    run_on_host "$instance" "bash /opt/deer-flow/deploy/aws/host/checks.sh resume"
    echo "resumed: $instance is running"
fi
