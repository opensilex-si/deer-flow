#!/usr/bin/env bash
# Create or update the spend alarm. Needs admin credentials.
#
#   put-alarm.sh <dollars-per-day>
set -euo pipefail

THRESHOLD=${1:?usage: put-alarm.sh <dollars-per-day>}
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=deploy/aws/common.sh
. "$HERE/../common.sh"
require_account

parameter() {
    aws ssm get-parameter --name "/deerflow/$1" --query Parameter.Value --output text
}
# The metric dimension of an application inference profile is taken to be the
# profile id, the last part of its ARN. Acceptance check 5 proves it. If the
# metrics stay empty there, set METRIC_ID_FORM=arn. The choice is stored, so that
# a later reset does not put the alarm back on metrics that stay empty.
if [ -n "${METRIC_ID_FORM:-}" ]; then
    aws ssm put-parameter --name /deerflow/metric-id-form --value "$METRIC_ID_FORM" --type String --overwrite >/dev/null
else
    METRIC_ID_FORM=$(aws ssm get-parameters --names /deerflow/metric-id-form --query 'Parameters[0].Value' --output text)
fi
model_id() {
    local arn
    arn=$(parameter "$1-profile-arn") || return 1
    if [ "$METRIC_ID_FORM" = "arn" ]; then echo "$arn"; else echo "${arn##*/}"; fi
}

sonnet=$(model_id sonnet)
haiku=$(model_id haiku)
function_arn=$(aws lambda get-function --function-name deerflow-breaker --query Configuration.FunctionArn --output text)
definition=$(python3 "$HERE/alarm.py" --threshold "$THRESHOLD" \
    --sonnet-model-id "$sonnet" --haiku-model-id "$haiku" \
    --action-arn "$function_arn")
aws cloudwatch put-metric-alarm --cli-input-json "$definition"
echo "alarm deerflow-daily-spend: threshold $THRESHOLD dollars per day"
