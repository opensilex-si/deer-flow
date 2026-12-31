#!/usr/bin/env bash
# Owner only. Re-arm the alarm, wait until CloudWatch has evaluated it, the
# meter and an independent price are both under the cap, then remove the spend
# cutoff. If this stops anywhere earlier, model calls stay refused. Only the
# trips seen at the start are removed, so a later trip keeps its deny.
#
# This changes no cap. After an interrupted cap change, run bootstrap-iam.sh
# again with the cap you want, then this.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=deploy/aws/common.sh
. "$HERE/common.sh"
# shellcheck source=deploy/aws/breaker/watch.sh
. "$HERE/breaker/watch.sh"
require_python
require_account
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

cap=$(aws ssm get-parameter --name /deerflow/daily-cap --query Parameter.Value --output text)
function_arn=$(aws lambda get-function --function-name deerflow-breaker --query Configuration.FunctionArn --output text)
require_alarm "$work" "$cap" "$function_arn" ||
    die "the alarm is not the meter's alarm at the stored cap of $cap dollars; run bootstrap-iam.sh with the cap you want"

# Listed once, before the re-arm. A later trip is not in the list.
trips=$(deny_policies)

rearm_alarm "$work"
await_alarm reset "$work" "$cap" "$function_arn" || die "the deny stays"

[ -n "$trips" ] || echo "no deny policy on the role"
for trip in $trips; do
    await_alarm reset "$work" "$cap" "$function_arn" || die "the remaining denies stay"
    aws iam delete-role-policy --role-name deerflow-instance --policy-name "$trip"
    echo "removed the deny policy $trip"
done
left=$(deny_policies)
[ -z "$left" ] || die "a new trip added a deny, which stays: $left"
echo "alarm armed at $cap dollars"
