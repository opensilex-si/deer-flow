#!/usr/bin/env bash
# One-time account setup, run by the owner with admin credentials (CloudShell).
# Creates the Bedrock profiles, the instance and breaker roles, the spend alarm,
# the snapshot policy, the budget and the SSM parameters. Safe to run twice; run
# it again to add the Cloudflare values once they exist.
#
# Required:  EXPECTED_ACCOUNT_ID=<12 digits> DAILY_CAP_USD=10 BUDGET_EMAIL=<address>
# Optional:  MONTHLY_BUDGET_USD (default 232 + 30 x DAILY_CAP_USD)
# Cloudflare (all optional on the first run):
#            PUBLIC_HOSTNAME, ACCESS_TEAM (without .cloudflareaccess.com),
#            ACCESS_AUD, TUNNEL_ID, TUNNEL_CREDENTIALS_FILE
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=deploy/aws/common.sh
. "$HERE/common.sh"
: "${DAILY_CAP_USD:?set DAILY_CAP_USD, for example 10}"
: "${BUDGET_EMAIL:?set BUDGET_EMAIL}"
MONTHLY_BUDGET_USD=${MONTHLY_BUDGET_USD:-$((232 + 30 * DAILY_CAP_USD))}

require_account
account=$EXPECTED_ACCOUNT_ID
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

put_parameter() { # name value [type]
    aws ssm put-parameter --name "/deerflow/$1" --value "$2" --type "${3:-String}" --overwrite >/dev/null
    echo "parameter /deerflow/$1 set"
}

# ── Application inference profiles ───────────────────────────────────────────
profile_arn() { # name source-model
    local arn
    arn=$(aws bedrock list-inference-profiles --type-equals APPLICATION \
        --query "inferenceProfileSummaries[?inferenceProfileName=='$1'].inferenceProfileArn | [0]" --output text) || return 1
    if [ "$arn" = "None" ] || [ -z "$arn" ]; then
        arn=$(aws bedrock create-inference-profile --inference-profile-name "$1" \
            --model-source "copyFrom=arn:aws:bedrock:$AWS_DEFAULT_REGION:$account:inference-profile/$2" \
            --tags key=app,value=deerflow --query inferenceProfileArn --output text) || return 1
    fi
    echo "$arn"
}
sonnet=$(profile_arn deerflow-sonnet us.anthropic.claude-sonnet-5-6)
haiku=$(profile_arn deerflow-haiku us.anthropic.claude-haiku-5-5)
put_parameter sonnet-profile-arn "$sonnet"
put_parameter haiku-profile-arn "$haiku"
put_parameter daily-cap "$DAILY_CAP_USD"

# ── Instance role ────────────────────────────────────────────────────────────
sed -e "s|__ACCOUNT__|$account|g" -e "s|__SONNET_PROFILE_ARN__|$sonnet|g" -e "s|__HAIKU_PROFILE_ARN__|$haiku|g" \
    "$HERE/policies/instance.template.json" >"$work/instance.json"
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
trust() { # service
    printf '{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Principal":{"Service":"%s"},"Action":"sts:AssumeRole"}]}' "$1"
}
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

# ── Spend cutoff: breaker role, Lambda, alarm ────────────────────────────────
if ! aws iam get-role --role-name deerflow-breaker >/dev/null 2>&1; then
    aws iam create-role --role-name deerflow-breaker --assume-role-policy-document "$(trust lambda.amazonaws.com)" \
        --tags Key=app,Value=deerflow >/dev/null
    sleep 15 # a new role takes a moment before Lambda can assume it
fi
aws iam put-role-policy --role-name deerflow-breaker --policy-name deerflow-breaker --policy-document "{
  \"Version\": \"2012-10-17\",
  \"Statement\": [
    {\"Effect\": \"Allow\", \"Action\": \"iam:PutRolePolicy\", \"Resource\": \"arn:aws:iam::$account:role/deerflow-instance\"},
    {\"Effect\": \"Allow\", \"Action\": [\"logs:CreateLogGroup\", \"logs:CreateLogStream\", \"logs:PutLogEvents\"],
     \"Resource\": \"arn:aws:logs:$AWS_DEFAULT_REGION:$account:log-group:/aws/lambda/deerflow-breaker*\"}
  ]}"
(cd "$HERE/breaker" && python3 -c 'import sys, zipfile; zipfile.ZipFile(sys.argv[1], "w").write("handler.py")' "$work/breaker.zip")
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
bash "$HERE/breaker/put-alarm.sh" "$DAILY_CAP_USD"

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
    echo "budget created at $MONTHLY_BUDGET_USD dollars a month"
else
    echo "budget exists; change its limit in the Billing console"
fi

# ── Cloudflare values ────────────────────────────────────────────────────────
[ -z "${PUBLIC_HOSTNAME:-}" ] || put_parameter hostname "$PUBLIC_HOSTNAME"
[ -z "${ACCESS_TEAM:-}" ] || put_parameter access-team "$ACCESS_TEAM"
[ -z "${ACCESS_AUD:-}" ] || put_parameter access-aud "$ACCESS_AUD"
[ -z "${TUNNEL_ID:-}" ] || put_parameter tunnel-id "$TUNNEL_ID"
if [ -n "${TUNNEL_CREDENTIALS_FILE:-}" ]; then
    put_parameter tunnel-credentials "$(cat "$TUNNEL_CREDENTIALS_FILE")" SecureString
fi
echo "done. Activate the 'app' cost allocation tag in Billing > Cost allocation tags."
