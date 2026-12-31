#!/usr/bin/env bash
# Owner only. Remove the spend cutoff and re-arm the alarm. An alarm acts only on
# a state change, so without the last step the cutoff stays disarmed.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export AWS_REGION=us-east-1 AWS_DEFAULT_REGION=us-east-1

cap=$(aws ssm get-parameter --name /deerflow/daily-cap --query Parameter.Value --output text)
if aws iam get-role-policy --role-name deerflow-instance --policy-name deerflow-breaker-deny >/dev/null 2>&1; then
    aws iam delete-role-policy --role-name deerflow-instance --policy-name deerflow-breaker-deny
    echo "removed the deny policy"
else
    echo "no deny policy on the role"
fi
bash "$HERE/breaker/put-alarm.sh" "$cap"
aws cloudwatch set-alarm-state --alarm-name deerflow-daily-spend --state-value OK --state-reason "reset by owner"
echo "alarm re-armed. If today's estimate is still over $cap dollars, it trips again."
