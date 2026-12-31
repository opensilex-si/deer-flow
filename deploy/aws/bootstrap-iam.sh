#!/usr/bin/env bash
# One-time account setup, run by the owner with admin credentials (CloudShell).
# Creates the Bedrock profiles, the breaker and meter, the spend alarm, the
# instance role, the snapshot policy, the budget and the SSM parameters. Safe to
# run again after it stops anywhere: run it to change the cap, to add a model of
# models.json, or to add the Cloudflare values once they exist.
#
# The first run of a new meter makes ten paid model calls (under $0.10). Run it
# when nobody is chatting, or the proof counts their calls too and stops.
#
# Required:  EXPECTED_ACCOUNT_ID=<12 digits> DAILY_CAP_USD=30 BUDGET_EMAIL=<address>
# Cloudflare (all optional on the first run):
#            PUBLIC_HOSTNAME, ACCESS_TEAM (without .cloudflareaccess.com),
#            ACCESS_AUD, TUNNEL_ID, TUNNEL_CREDENTIALS_FILE
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=deploy/aws/common.sh
. "$HERE/common.sh"
# shellcheck source=deploy/aws/breaker/watch.sh
. "$HERE/breaker/watch.sh"
: "${DAILY_CAP_USD:?set DAILY_CAP_USD, for example 30}"
: "${BUDGET_EMAIL:?set BUDGET_EMAIL}"
[[ $DAILY_CAP_USD =~ ^[1-9][0-9]*$ ]] || die "DAILY_CAP_USD must be whole dollars"
MONTHLY_BUDGET_USD=$((118 + 30 * DAILY_CAP_USD))

require_account
account=$EXPECTED_ACCOUNT_ID
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

put_parameter() { # name value [type]
    aws ssm put-parameter --name "/deerflow/$1" --value "$2" --type "${3:-String}" --overwrite >/dev/null
    echo "parameter /deerflow/$1 set"
}
trust() { # service
    printf '{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Principal":{"Service":"%s"},"Action":"sts:AssumeRole"}]}' "$1"
}
lambda_role() { # name
    if ! aws iam get-role --role-name "$1" >/dev/null 2>&1; then
        aws iam create-role --role-name "$1" --assume-role-policy-document "$(trust lambda.amazonaws.com)" \
            --tags Key=app,Value=deerflow >/dev/null
        sleep 15 # a new role takes a moment before Lambda can assume it
    fi
}
logs_statement() { # function
    printf '{"Effect":"Allow","Action":["logs:CreateLogGroup","logs:CreateLogStream","logs:PutLogEvents"],"Resource":"arn:aws:logs:%s:%s:log-group:/aws/lambda/%s*"}' \
        "$AWS_DEFAULT_REGION" "$account" "$1"
}
# The same bytes from any checkout, so that an unchanged meter keeps its proof.
zip_files() { # archive file...
    python3 -c 'import os, sys, zipfile
with zipfile.ZipFile(sys.argv[1], "w") as archive:
    for path in sys.argv[2:]:
        with open(path, "rb") as source:
            info = zipfile.ZipInfo(os.path.basename(path))
            info.external_attr = 0o644 << 16
            archive.writestr(info, source.read())' "$@"
}

# ── Application inference profiles ───────────────────────────────────────────
profile_arns "$work/arns.json"
models=$(python3 "$HERE/registry.py" names)
while read -r key name source <&3; do
    arn=$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1])).get(sys.argv[2], ""))' "$work/arns.json" "$key")
    if [ -z "$arn" ]; then
        arn=$(aws bedrock create-inference-profile --inference-profile-name "$name" \
            --model-source "copyFrom=arn:aws:bedrock:$AWS_DEFAULT_REGION:$account:inference-profile/$source" \
            --tags key=app,value=deerflow --query inferenceProfileArn --output text)
    fi
    aws bedrock get-inference-profile --inference-profile-identifier "$arn" --query "models[].modelArn" \
        --output json >"$work/$key.json"
done 3<<<"$models"
profile_arns "$work/arns.json"
# Fails on a profile that copies another model. Applied only after the cutoff
# covers these models.
python3 "$HERE/registry.py" policy "$account" "$work/arns.json" "$work" >"$work/instance.json"

# ── Spend cutoff: breaker role, Lambda, alarm ────────────────────────────────
lambda_role deerflow-breaker
aws iam put-role-policy --role-name deerflow-breaker --policy-name deerflow-breaker --policy-document "{
  \"Version\": \"2012-10-17\",
  \"Statement\": [
    {\"Effect\": \"Allow\", \"Action\": \"iam:PutRolePolicy\", \"Resource\": \"arn:aws:iam::$account:role/deerflow-instance\"},
    $(logs_statement deerflow-breaker)
  ]}"
zip_files "$work/breaker.zip" "$HERE/breaker/handler.py"
if ! aws lambda get-function --function-name deerflow-breaker >/dev/null 2>&1; then
    aws lambda create-function --function-name deerflow-breaker --runtime python3.13 --handler handler.handler \
        --role "arn:aws:iam::$account:role/deerflow-breaker" --environment "Variables={ROLE_NAME=deerflow-instance}" \
        --timeout 30 --zip-file "fileb://$work/breaker.zip" --tags app=deerflow >/dev/null
else
    aws lambda update-function-code --function-name deerflow-breaker --zip-file "fileb://$work/breaker.zip" >/dev/null
fi
aws lambda wait function-active-v2 --function-name deerflow-breaker
if ! aws lambda get-policy --function-name deerflow-breaker 2>/dev/null | grep -q deerflow-alarm; then
    aws lambda add-permission --function-name deerflow-breaker --statement-id deerflow-alarm \
        --action lambda:InvokeFunction --principal lambda.alarms.cloudwatch.amazonaws.com \
        --source-account "$account" >/dev/null
fi
# ── Spend estimate: meter Lambda, once a minute ──────────────────────────────
lambda_role deerflow-meter
aws iam put-role-policy --role-name deerflow-meter --policy-name deerflow-meter --policy-document "{
  \"Version\": \"2012-10-17\",
  \"Statement\": [
    {\"Effect\": \"Allow\", \"Action\": \"cloudwatch:GetMetricData\", \"Resource\": \"*\"},
    {\"Effect\": \"Allow\", \"Action\": \"cloudwatch:PutMetricData\", \"Resource\": \"*\",
     \"Condition\": {\"StringEquals\": {\"cloudwatch:namespace\": \"deerflow\"}}},
    $(logs_statement deerflow-meter)
  ]}"
zip_files "$work/meter.zip" "$HERE/breaker/meter.py" "$HERE/breaker/spend.py" "$HERE/models.json"
python3 -c 'import json, sys
print(json.dumps({"Variables": {"MODEL_IDS": json.dumps(json.load(open(sys.argv[1])), sort_keys=True)}}))' \
    "$work/arns.json" >"$work/meter-env.json"
if ! aws lambda get-function --function-name deerflow-meter >/dev/null 2>&1; then
    aws lambda create-function --function-name deerflow-meter --runtime python3.13 --handler meter.handler \
        --role "arn:aws:iam::$account:role/deerflow-meter" --environment "file://$work/meter-env.json" \
        --timeout 60 --zip-file "fileb://$work/meter.zip" --tags app=deerflow >/dev/null
    aws lambda wait function-active-v2 --function-name deerflow-meter
else
    aws lambda update-function-code --function-name deerflow-meter --zip-file "fileb://$work/meter.zip" >/dev/null
    aws lambda wait function-updated-v2 --function-name deerflow-meter
    aws lambda update-function-configuration --function-name deerflow-meter \
        --environment "file://$work/meter-env.json" >/dev/null
    aws lambda wait function-updated-v2 --function-name deerflow-meter
fi
rule=$(aws events put-rule --name deerflow-meter --schedule-expression "rate(1 minute)" --state ENABLED \
    --tags Key=app,Value=deerflow --query RuleArn --output text)
if ! aws lambda get-policy --function-name deerflow-meter 2>/dev/null | grep -q deerflow-schedule; then
    aws lambda add-permission --function-name deerflow-meter --statement-id deerflow-schedule \
        --action lambda:InvokeFunction --principal events.amazonaws.com --source-arn "$rule" >/dev/null
fi
meter_arn=$(aws lambda get-function --function-name deerflow-meter --query Configuration.FunctionArn --output text)
failed=$(aws events put-targets --rule deerflow-meter --targets "Id=meter,Arn=$meter_arn" --query FailedEntryCount --output text)
[ "$failed" = 0 ] || die "the schedule did not take the meter as its target"

# ── Cutover: the alarm moves only to a meter that has been shown to count ─────
python3 "$HERE/breaker/prove.py" proof "$work/arns.json"
python3 "$HERE/breaker/prove.py" gate "$work/arns.json"
put_parameter daily-cap "$DAILY_CAP_USD"
bash "$HERE/breaker/put-alarm.sh" "$DAILY_CAP_USD"
breaker_arn=$(aws lambda get-function --function-name deerflow-breaker --query Configuration.FunctionArn --output text)
rearm_alarm "$work"
await_alarm armed "$work" "$DAILY_CAP_USD" "$breaker_arn" ||
    die "the alarm is not armed and OK; the instance role was not changed. Run this again"

# ── Instance role ────────────────────────────────────────────────────────────
policy_arn="arn:aws:iam::$account:policy/deerflow-instance"
if ! aws iam get-policy --policy-arn "$policy_arn" >/dev/null 2>&1; then
    aws iam create-policy --policy-name deerflow-instance --policy-document "file://$work/instance.json" >/dev/null
else
    # A managed policy holds five versions. Drop the old ones first.
    for version in $(aws iam list-policy-versions --policy-arn "$policy_arn" \
        --query "Versions[?IsDefaultVersion==\`false\`].VersionId" --output text); do
        aws iam delete-policy-version --policy-arn "$policy_arn" --version-id "$version"
    done
    aws iam create-policy-version --policy-arn "$policy_arn" \
        --policy-document "file://$work/instance.json" --set-as-default >/dev/null
fi
if ! aws iam get-role --role-name deerflow-instance >/dev/null 2>&1; then
    aws iam create-role --role-name deerflow-instance --assume-role-policy-document "$(trust ec2.amazonaws.com)" \
        --permissions-boundary "$policy_arn" --tags Key=app,Value=deerflow >/dev/null
fi
aws iam put-role-permissions-boundary --role-name deerflow-instance --permissions-boundary "$policy_arn"
aws iam attach-role-policy --role-name deerflow-instance --policy-arn "$policy_arn"
if ! aws iam get-instance-profile --instance-profile-name deerflow-instance >/dev/null 2>&1; then
    aws iam create-instance-profile --instance-profile-name deerflow-instance >/dev/null
fi
if [ "$(aws iam get-instance-profile --instance-profile-name deerflow-instance --query 'length(InstanceProfile.Roles)' --output text)" = "0" ]; then
    aws iam add-role-to-instance-profile --instance-profile-name deerflow-instance --role-name deerflow-instance
fi
echo "instance role ready"

# ── Daily snapshots of the data volume, keep 7 ───────────────────────────────
aws iam get-role --role-name AWSDataLifecycleManagerDefaultRole >/dev/null 2>&1 ||
    aws dlm create-default-role >/dev/null
dlm_role=$(aws iam get-role --role-name AWSDataLifecycleManagerDefaultRole --query Role.Arn --output text)
existing=$(aws dlm get-lifecycle-policies --target-tags deerflow-data=deerflow --query 'Policies[0].PolicyId' --output text)
if [ "$existing" = "None" ] || [ -z "$existing" ]; then
    aws dlm create-lifecycle-policy --description "DeerFlow data volume daily snapshots" --state ENABLED \
        --execution-role-arn "$dlm_role" \
        --tags app=deerflow --policy-details '{
          "PolicyType": "EBS_SNAPSHOT_MANAGEMENT",
          "ResourceTypes": ["VOLUME"],
          "TargetTags": [{"Key": "deerflow-data", "Value": "deerflow"}],
          "Schedules": [{"Name": "daily", "CopyTags": true,
            "CreateRule": {"Interval": 24, "IntervalUnit": "HOURS", "Times": ["09:00"]},
            "RetainRule": {"Count": 7}}]}' >/dev/null
fi
echo "snapshot policy ready"

# ── Budget (email only, credits excluded) ────────────────────────────────────
if ! aws budgets describe-budget --account-id "$account" --budget-name deerflow >/dev/null 2>&1; then
    notification() { # percent
        printf '{"Notification":{"NotificationType":"ACTUAL","ComparisonOperator":"GREATER_THAN","Threshold":%s,"ThresholdType":"PERCENTAGE"},"Subscribers":[{"SubscriptionType":"EMAIL","Address":"%s"}]}' "$1" "$BUDGET_EMAIL"
    }
    aws budgets create-budget --account-id "$account" \
        --budget "{\"BudgetName\":\"deerflow\",\"BudgetType\":\"COST\",\"TimeUnit\":\"MONTHLY\",\"BudgetLimit\":{\"Amount\":\"$MONTHLY_BUDGET_USD\",\"Unit\":\"USD\"},\"CostFilters\":{\"TagKeyValue\":[\"user:app\$deerflow\"]},\"CostTypes\":{\"IncludeCredit\":false}}" \
        --notifications-with-subscribers "[$(notification 80),$(notification 100)]"
else
    # Only the limit changes. Filters and credit setting stay as they are.
    aws budgets describe-budget --account-id "$account" --budget-name deerflow --query Budget --output json >"$work/budget.json"
    python3 -c 'import json, sys
budget = json.load(open(sys.argv[1]))
budget["BudgetLimit"] = {"Amount": sys.argv[2], "Unit": "USD"}
budget.pop("CalculatedSpend", None)
budget.pop("LastUpdatedTime", None)
print(json.dumps(budget))' "$work/budget.json" "$MONTHLY_BUDGET_USD" >"$work/new-budget.json"
    aws budgets update-budget --account-id "$account" --new-budget "file://$work/new-budget.json"
fi
limit=$(aws budgets describe-budget --account-id "$account" --budget-name deerflow --query Budget.BudgetLimit.Amount --output text)
awk -v a="$limit" -v b="$MONTHLY_BUDGET_USD" 'BEGIN { exit !(a + 0 == b + 0) }' || die "the budget limit reads $limit"
echo "budget at $MONTHLY_BUDGET_USD dollars a month"

# What the host writes into its config. Last, so it names only usable models.
put_parameter model-arns "$(cat "$work/arns.json")"

# ── Cloudflare values ────────────────────────────────────────────────────────
[ -z "${PUBLIC_HOSTNAME:-}" ] || put_parameter hostname "$PUBLIC_HOSTNAME"
[ -z "${ACCESS_TEAM:-}" ] || put_parameter access-team "$ACCESS_TEAM"
[ -z "${ACCESS_AUD:-}" ] || put_parameter access-aud "$ACCESS_AUD"
[ -z "${TUNNEL_ID:-}" ] || put_parameter tunnel-id "$TUNNEL_ID"
if [ -n "${TUNNEL_CREDENTIALS_FILE:-}" ]; then
    put_parameter tunnel-credentials "$(cat "$TUNNEL_CREDENTIALS_FILE")" SecureString
fi
echo "done. Activate the 'app' cost allocation tag in Billing > Cost allocation tags."
