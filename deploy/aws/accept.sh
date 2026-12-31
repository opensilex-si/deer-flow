#!/usr/bin/env bash
# Acceptance checks. Rerunnable.
#
#   accept.sh pre       checks 1-4, before the DNS route (deploy role)
#   accept.sh host      checks 2-4, with the site closed after an update
#   accept.sh breaker   check 5 (owner: admin credentials)
#   accept.sh public    check 7, after the DNS route
#
#   accept.sh reboot    check 4 across a reboot, with the site open
#
# Check 6 is restore.sh.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=deploy/aws/lib.sh
. "$HERE/lib.sh"
# shellcheck source=deploy/aws/breaker/watch.sh
. "$HERE/breaker/watch.sh"

fail() { die "FAIL: $*"; }
checks=/opt/deer-flow/deploy/aws/host/checks.sh

pre() {
    local instance group ip inbound port
    instance=$(stack_output "$STACK" InstanceId)
    group=$(stack_output "$STACK" SecurityGroupId)

    echo "== 1. connector config and closed ports"
    inbound=$(aws ec2 describe-security-groups --group-ids "$group" --query 'length(SecurityGroups[0].IpPermissions)' --output text)
    [ "$inbound" = 0 ] || fail "the security group has inbound rules"
    run_on_host "$instance" "bash $checks ingress"
    ip=$(aws ec2 describe-instances --instance-ids "$instance" --query 'Reservations[0].Instances[0].PublicIpAddress' --output text)
    if [ "$ip" != None ]; then
        for port in ${CLOSED_PORTS:-22 80 443 2026 8001}; do
            ! python3 -c 'import socket, sys; socket.create_connection((sys.argv[1], int(sys.argv[2])), timeout=5)' "$ip" "$port" 2>/dev/null ||
                fail "port $port is open"
        done
    fi
    echo "ok: no inbound rules, ports time out"

    host_checks
    echo "checks 1-4 passed. Then: accept.sh reboot, check 5, restore.sh."
}

host_checks() {
    local instance
    instance=$(stack_output "$STACK" InstanceId)
    echo "== 2. chat on every model"
    run_on_host "$instance" "bash $checks chat"
    echo "== 3. sandbox boundary"
    run_on_host "$instance" "bash $checks sandbox"
    echo "== 4. start guard"
    run_on_host "$instance" "bash $checks guard"
    echo "== self-registration is closed"
    run_on_host "$instance" "bash $checks register"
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
    local instance cap started count names function_arn work
    require_python
    instance=$(stack_output "$STACK" InstanceId)
    cap=$(aws ssm get-parameter --name /deerflow/daily-cap --query Parameter.Value --output text)
    names=$(python3 "$HERE/registry.py" offered)
    count=$(wc -l <<<"$names" | tr -d ' ')
    # Every model once, each with this outcome, from a command that succeeded.
    all_report() { # answers|denied
        local reported
        reported=$(models "$instance") || return 1
        [ "$(LC_ALL=C sort <<<"$reported")" = "$(awk -v word="$1" '{ print $0, word }' <<<"$names" | LC_ALL=C sort)" ]
    }
    all_answer() { all_report answers; }
    all_denied() { all_report denied; }
    denied() { [ -n "$(deny_policies)" ]; }

    echo "== 5. breaker"
    local trips
    trips=$(deny_policies) || fail "cannot list the policies of the instance role"
    [ -z "$trips" ] || fail "a deny is already on the role; run breaker-reset.sh"
    function_arn=$(aws lambda get-function --function-name deerflow-breaker --query Configuration.FunctionArn --output text)
    work=$(mktemp -d)
    # This check overwrites the threshold, so only a finished cutover may start it.
    require_alarm "$work" "$cap" "$function_arn" ||
        fail "the alarm is not the meter's alarm at the stored cap of $cap dollars; run bootstrap-iam.sh"
    all_answer || fail "all $count models must answer first"

    started=$(date -u +%Y-%m-%dT%H:%M:%SZ)
    restore() {
        bash "$HERE/breaker/put-alarm.sh" "$cap"
        require_alarm "$work" "$cap" "$function_arn" || fail "the alarm did not go back to $cap dollars"
        rm -rf "$work"
        bash "$HERE/breaker-reset.sh"
    }
    trap restore EXIT
    # The calls above are in the meter's next estimate, which this trips on.
    bash "$HERE/breaker/put-alarm.sh" 0.000001
    wait_for "the deny policy" denied
    history=$(aws cloudwatch describe-alarm-history --alarm-name deerflow-daily-spend --history-item-type Action \
        --start-date "$started" --query 'AlarmHistoryItems[].HistorySummary' --output text)
    grep -qi 'lambda' <<<"$history" || fail "no Lambda action in the alarm history: $history"
    logged() {
        aws logs filter-log-events --log-group-name /aws/lambda/deerflow-breaker --filter-pattern '"deerflow-breaker-deny"' \
            --start-time "$(($(date +%s) - 3600))000" --query 'events[0].message' --output text 2>/dev/null | grep -q deerflow-breaker-deny
    }
    wait_for "the Lambda log" logged
    wait_for "all $count models to be denied" all_denied
    echo "ok: alarm action, log, policy and explicit deny on every model"

    trap - EXIT
    restore
    wait_for "every model to answer again" all_answer
    echo "check 5 passed; the alarm is back at $cap dollars"
}

login_redirect() { # location team audience
    python3 - "$@" <<'PY'
import sys, urllib.parse

location, team, audience = sys.argv[1:]
url = urllib.parse.urlsplit(location)
ok = (
    url.scheme == "https"
    and url.netloc == f"{team}.cloudflareaccess.com"
    and url.path.startswith("/cdn-cgi/access/login/")
    and urllib.parse.parse_qs(url.query).get("kid") == [audience]
)
sys.exit(0 if ok else 1)
PY
}

public() {
    local host team audience path forged headers code location values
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
            headers=$(curl -sS -o /dev/null -D - --max-time 30 ${forged:+-H "$forged"} "https://$host$path" | tr -d '\r')
            code=$(awk 'NR == 1 { print $2 }' <<<"$headers")
            location=$(sed -n 's/^[Ll]ocation: //p' <<<"$headers")
            [[ $code == 30[12378] ]] || fail "$path answers $code, not a redirect"
            login_redirect "$location" "$team" "$audience" ||
                fail "$path does not redirect to the login of this Access application"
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

# The host restarts and must come back by itself: same data, same admins, and the
# connector running without anyone starting it.
reboot_check() {
    local instance marker recorded sha admins boot new=""
    instance=$(stack_output "$STACK" InstanceId)
    marker="docker exec -i -w /app/backend -e PYTHONPATH=. deer-flow-gateway .venv/bin/python - %s </opt/deer-flow/deploy/aws/host/restore_marker.py
bash $checks admin | sed 's/^/ADMIN /'"
    # shellcheck disable=SC2059
    recorded=$(run_on_host "$instance" "set -euo pipefail
$(printf "$marker" write)
sync" | tr -d '\r')
    sha=$(sed -n 's/^SHA //p' <<<"$recorded")
    admins=$(sed -n 's/^ADMIN //p' <<<"$recorded")
    [ -n "$sha" ] && [ -n "$admins" ] || fail "could not record the marker and the admin"
    # shellcheck disable=SC2016 # expands on the host
    boot_id() {
        run_on_host "$instance" 'echo "BOOT $(cat /proc/sys/kernel/random/boot_id)"' | tr -d '\r' | sed -n 's/^BOOT //p'
    }
    boot=$(boot_id)
    [ -n "$boot" ] || fail "could not read the boot id"
    aws ec2 reboot-instances --instance-ids "$instance"
    for _ in $(seq 60); do
        sleep 10
        new=$(boot_id 2>/dev/null) || continue
        [ -z "$new" ] || [ "$new" = "$boot" ] || break
    done
    [ -n "$new" ] && [ "$new" != "$boot" ] || fail "the host did not restart"
    # shellcheck disable=SC2059
    recorded=$(run_on_host "$instance" "set -euo pipefail
for _ in \$(seq 60); do docker exec deer-flow-gateway true 2>/dev/null && break; sleep 10; done
$(printf "$marker" "verify $sha")" | tr -d '\r')
    [ "$(sed -n 's/^ADMIN //p' <<<"$recorded")" = "$admins" ] || fail "the admin accounts changed over the reboot"
    # shellcheck disable=SC2016 # expands on the host
    run_on_host "$instance" 'for _ in $(seq 60); do systemctl is-active --quiet deerflow-cloudflared && break; sleep 10; done
systemctl is-active deerflow-cloudflared'
    echo "the reboot check passed: same data and admins, and the connector came back"
}

case ${1:-} in
pre) pre ;;
reboot) reboot_check ;;
host) host_checks ;;
breaker) breaker ;;
public) public ;;
*) die "usage: accept.sh pre|host|reboot|breaker|public" ;;
esac
