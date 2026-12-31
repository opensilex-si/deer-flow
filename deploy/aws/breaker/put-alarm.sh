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

function_arn=$(aws lambda get-function --function-name deerflow-breaker --query Configuration.FunctionArn --output text)
definition=$(python3 "$HERE/alarm.py" --threshold "$THRESHOLD" --action-arn "$function_arn")
aws cloudwatch put-metric-alarm --cli-input-json "$definition"
echo "alarm deerflow-daily-spend: threshold $THRESHOLD dollars per day"
