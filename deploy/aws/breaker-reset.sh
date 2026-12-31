#!/usr/bin/env bash
# Owner only. Re-arm the alarm, prove it is healthy and below the cap, then
# remove the spend cutoff. If this stops anywhere earlier, model calls stay
# refused. Only the trips seen here are removed, so a later trip keeps its deny.
# An alarm acts only on a state change, so the state is set to OK for a later
# trip to be acted on.
#
# After a day with no model calls there is no metric to read. Check in the
# console that there were none, then run with NO_USAGE=1.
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

# Listed before the health check. A later trip is not in the list, and an earlier
# one has put the alarm in ALARM, which the check refuses.
trips=$(deny_policies)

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
# shellcheck disable=SC2016 # JMESPath literals
evidence=$(aws cloudwatch get-metric-data --metric-data-queries "$queries" --start-time "$((now - 86400))" \
    --end-time "$now" --output text \
    --query '[MetricDataResults[?Id==`dollars`]|[0].StatusCode, max(MetricDataResults[?Id==`dollars`].Values[])]')
read -r status estimate <<<"$evidence"
# None is a successful answer with no such result; anything else is partial.
[ "$status" = Complete ] || [ "$status" = None ] || die "the metric data is incomplete ($status); the deny stays"
if [ "$estimate" = None ]; then
    [ "${NO_USAGE:-0}" = 1 ] ||
        die "there is no metric data for the last day; the deny stays. If there were no model calls, run with NO_USAGE=1"
else
    awk -v e="$estimate" -v c="$cap" 'BEGIN { exit !(e ~ /^[0-9.eE+-]+$/ && e + 0 < c + 0) }' ||
        die "the estimate for the last day is $estimate dollars, not below $cap; the deny stays"
fi

[ -n "$trips" ] || echo "no deny policy on the role"
for trip in $trips; do
    aws iam delete-role-policy --role-name deerflow-instance --policy-name "$trip"
    echo "removed the deny policy $trip"
done
left=$(deny_policies)
[ -z "$left" ] || die "a new trip added a deny, which stays: $left"
echo "alarm armed at $cap dollars"
