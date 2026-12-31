#!/usr/bin/env bash
# Owner only. Re-arm the alarm, prove it is healthy and below the cap, then
# remove the spend cutoff. The deny goes last: if this stops anywhere earlier,
# model calls stay refused. An alarm acts only on a state change, so the state is
# set to OK for a later trip to be acted on.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=deploy/aws/common.sh
. "$HERE/common.sh"
require_account

alarm_name=deerflow-daily-spend
describe() { # query [output]
    aws cloudwatch describe-alarms --alarm-names "$alarm_name" --query "MetricAlarms[0].$1" --output "${2:-text}"
}

cap=$(aws ssm get-parameter --name /deerflow/daily-cap --query Parameter.Value --output text)
bash "$HERE/breaker/put-alarm.sh" "$cap"
aws cloudwatch set-alarm-state --alarm-name "$alarm_name" --state-value OK --state-reason "reset by owner"

function_arn=$(aws lambda get-function --function-name deerflow-breaker --query Configuration.FunctionArn --output text)
# shellcheck disable=SC2016 # JMESPath literals
health=$(describe '[StateValue,Threshold,ActionsEnabled,AlarmActions[0]]')
read -r state threshold enabled action <<<"$health"
# shellcheck disable=SC2015 # die runs when any condition fails
[ "$state" = OK ] && [ "$enabled" = True ] && [ "$action" = "$function_arn" ] &&
    awk -v a="$threshold" -v b="$cap" 'BEGIN { exit !(a + 0 == b + 0) }' ||
    die "the alarm is not healthy ($health); the deny stays"
queries=$(describe Metrics json)
now=$(date +%s)
# shellcheck disable=SC2016 # a JMESPath literal
estimate=$(aws cloudwatch get-metric-data --metric-data-queries "$queries" --start-time "$((now - 86400))" \
    --end-time "$now" --query 'max(MetricDataResults[?Id==`dollars`].Values[])' --output text)
[ "$estimate" != None ] || estimate=0
awk -v e="$estimate" -v c="$cap" 'BEGIN { exit !(e ~ /^[0-9.eE+-]+$/ && e + 0 < c + 0) }' ||
    die "the estimate for the last day is $estimate dollars, not below $cap; the deny stays"

if found=$(aws iam get-role-policy --role-name deerflow-instance --policy-name deerflow-breaker-deny 2>&1); then
    aws iam delete-role-policy --role-name deerflow-instance --policy-name deerflow-breaker-deny
    echo "removed the deny policy"
    # A trip between the check and the removal would have been undone by it.
    state=$(describe StateValue) || state=unknown
    if [ "$state" != OK ]; then
        aws lambda invoke --function-name deerflow-breaker /dev/null >/dev/null
        die "the alarm is $state after the removal; the deny is back"
    fi
elif [[ $found == *NoSuchEntity* ]]; then
    echo "no deny policy on the role"
else
    die "cannot look up the deny policy: $found"
fi
echo "alarm armed at $cap dollars"
