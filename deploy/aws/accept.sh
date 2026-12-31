#!/usr/bin/env bash
# Acceptance checks. Rerunnable.
#
#   accept.sh pre       checks 1-4, before the DNS route (deploy role)
#   accept.sh host      checks 2-4, with the site closed after an update
#   accept.sh breaker   check 5 (owner: admin credentials)
#   accept.sh public    check 7, after the DNS route
#
# Check 6 is restore.sh. Check 4 also wants a reboot, then `pre` again.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=deploy/aws/lib.sh
. "$HERE/lib.sh"

fail() { die "FAIL: $*"; }
checks=/opt/deer-flow/deploy/aws/host/checks.sh

pre() {
    local instance group ip inbound port
    instance=$(stack_output "$STACK" InstanceId)
    group=$(stack_output "$STACK" SecurityGroupId)

    echo "== 1. connector config and closed ports"
    inbound=$(aws ec2 describe-security-groups --group-ids "$group" --query 'length(SecurityGroups[0].IpPermissions)' --output text)
    [ "$inbound" = 0 ] || fail "the security group has inbound rules"
    run_on_host "$instance" "set -euo pipefail
python3 - <<'PY'
import subprocess, yaml
def parameter(name):
    command = ['aws', 'ssm', 'get-parameter', '--region', 'us-east-1', '--name', '/deerflow/' + name, '--query', 'Parameter.Value', '--output', 'text']
    return subprocess.check_output(command, text=True).strip()
rules = [r for r in yaml.safe_load(open('/run/cloudflared/config.yml'))['ingress'] if 'hostname' in r]
assert rules, 'no hostname rule'
for rule in rules:
    access = rule['originRequest']['access']
    assert access == {'required': True, 'teamName': parameter('access-team'), 'audTag': [parameter('access-aud')]}, access
print('ok: the connector requires the Access token of this application')
PY
systemctl is-active deerflow-cloudflared"
    ip=$(aws ec2 describe-instances --instance-ids "$instance" --query 'Reservations[0].Instances[0].PublicIpAddress' --output text)
    if [ "$ip" != None ]; then
        for port in 22 80 443 2026 8001; do
            ! python3 -c 'import socket, sys; socket.create_connection((sys.argv[1], int(sys.argv[2])), timeout=5)' "$ip" "$port" 2>/dev/null ||
                fail "port $port is open"
        done
    fi
    echo "ok: no inbound rules, ports time out"

    host_checks
    echo "checks 1-4 passed. Reboot and run again, then check 5, then restore.sh."
}

host_checks() {
    local instance
    instance=$(stack_output "$STACK" InstanceId)
    echo "== 2. chat on both models"
    run_on_host "$instance" "bash $checks chat"
    echo "== 3. sandbox boundary"
    run_on_host "$instance" "bash $checks sandbox"
    echo "== 4. start guard"
    run_on_host "$instance" "bash $checks guard"
}

# Prints `name answers|denied` per model.
models() { # instance
    run_on_host "$1" "bash $checks models" | tr -d '\r' | sed -n 's/^MODEL //p'
}

wait_for() { # label command...
    local label=$1
    shift
    for _ in $(seq 60); do
        "$@" && return
        sleep 30
    done
    fail "timed out waiting for $label"
}

breaker() {
    local instance cap started model_ids
    instance=$(stack_output "$STACK" InstanceId)
    cap=$(aws ssm get-parameter --name /deerflow/daily-cap --query Parameter.Value --output text)
    denied() { aws iam get-role-policy --role-name deerflow-instance --policy-name deerflow-breaker-deny >/dev/null 2>&1; }

    echo "== 5. breaker"
    ! denied || fail "a deny is already on the role; run breaker-reset.sh"
    [ "$(models "$instance" | grep -c ' answers$')" = 2 ] || fail "both models must answer first"

    # The same metrics the alarm reads, one profile at a time. Written again
    # first, so that a METRIC_ID_FORM given to this run takes effect.
    bash "$HERE/breaker/put-alarm.sh" "$cap"
    model_ids=$(aws cloudwatch describe-alarms --alarm-names deerflow-daily-spend \
        --query "MetricAlarms[0].Metrics[?MetricStat.Metric.MetricName=='OutputTokenCount'].MetricStat.Metric.Dimensions[0].Value" --output text)
    [ "$(wc -w <<<"$model_ids")" -eq 2 ] || fail "the alarm does not name two profiles"
    has_tokens() {
        local total
        total=$(aws cloudwatch get-metric-statistics --namespace AWS/Bedrock --metric-name OutputTokenCount \
            --dimensions "Name=ModelId,Value=$1" --statistics Sum --period 86400 \
            --start-time "$(($(date +%s) - 86400))" --end-time "$(date +%s)" \
            --query 'sum(Datapoints[].Sum)' --output text)
        [ "${total%.*}" -gt 0 ] 2>/dev/null
    }
    for id in $model_ids; do
        wait_for "tokens for $id (if the models answer, try METRIC_ID_FORM=arn)" has_tokens "$id"
        echo "ok: the metric has tokens for $id"
    done

    started=$(date -u +%Y-%m-%dT%H:%M:%SZ)
    restore() {
        bash "$HERE/breaker-reset.sh"
    }
    trap restore EXIT
    bash "$HERE/breaker/put-alarm.sh" 0.000001
    models "$instance" >/dev/null
    wait_for "the deny policy" denied
    history=$(aws cloudwatch describe-alarm-history --alarm-name deerflow-daily-spend --history-item-type Action \
        --start-date "$started" --query 'AlarmHistoryItems[].HistorySummary' --output text)
    grep -qi 'lambda' <<<"$history" || fail "no Lambda action in the alarm history: $history"
    logged() {
        aws logs filter-log-events --log-group-name /aws/lambda/deerflow-breaker --filter-pattern '"deerflow-breaker-deny"' \
            --start-time "$(($(date +%s) - 3600))000" --query 'events[0].message' --output text 2>/dev/null | grep -q deerflow-breaker-deny
    }
    wait_for "the Lambda log" logged
    both_denied() { [ "$(models "$instance" | grep -c ' denied$')" = 2 ]; }
    wait_for "both models to be denied" both_denied
    echo "ok: alarm action, log, policy and explicit deny on both models"

    trap - EXIT
    restore
    both_answer() { [ "$(models "$instance" | grep -c ' answers$')" = 2 ]; }
    wait_for "both models to answer again" both_answer
    echo "check 5 passed; the alarm is back at $cap dollars"
}

public() {
    local host team audience path forged headers location values
    # shellcheck disable=SC2016 # expands on the host
    values=$(run_on_host "$(stack_output "$STACK" InstanceId)" 'for name in hostname access-team access-aud; do
echo "VALUE $name $(aws ssm get-parameter --region us-east-1 --name /deerflow/$name --query Parameter.Value --output text)"
done' | tr -d '\r')
    host=$(sed -n 's/^VALUE hostname //p' <<<"$values")
    team=$(sed -n 's/^VALUE access-team //p' <<<"$values")
    audience=$(sed -n 's/^VALUE access-aud //p' <<<"$values")
    [ -n "$host" ] && [ -n "$team" ] && [ -n "$audience" ] || fail "could not read the Access values"
    echo "== 7. anonymous and forged requests"
    for path in / /api/v1/auth/setup-status; do
        for forged in "" "Cf-Access-Jwt-Assertion: forged"; do
            headers=$(curl -sS -o /dev/null -D - --max-time 30 ${forged:+-H "$forged"} "https://$host$path")
            location=$(tr -d '\r' <<<"$headers" | sed -n 's/^[Ll]ocation: //p')
            [[ $location == "https://$team.cloudflareaccess.com/"* ]] || fail "$path does not redirect to the Access login"
            [[ $location == *"kid=$audience"* ]] || fail "$path redirects for another Access application"
            echo "ok: $path ${forged:+with a forged token }redirects to the login"
        done
    done
    cat <<'EOT'
Now, in a browser:
  1. log in, load the app, and run a task that takes longer than 125 seconds;
     it must stream to its end.
  2. once, as the owner: set the SSM parameter /deerflow/access-aud to a wrong
     value, restart deerflow-cloudflared on the host, confirm the browser is
     refused, then put the right value back and restart again.
If anything fails, delete the DNS record.
EOT
}

case ${1:-} in
pre) pre ;;
host) host_checks ;;
breaker) breaker ;;
public) public ;;
*) die "usage: accept.sh pre|host|breaker|public" ;;
esac
