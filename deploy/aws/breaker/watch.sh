# shellcheck shell=bash
# The spend alarm, seen from the operator scripts. Source after common.sh.
# Every function takes a work directory that evidence.py reads.

alarm_name=deerflow-daily-spend
BREAKER_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

alarm_history() { # file
    aws cloudwatch describe-alarm-history --alarm-name "$alarm_name" --history-item-type StateUpdate \
        --query "AlarmHistoryItems[].{Timestamp:Timestamp,HistorySummary:HistorySummary,HistoryData:HistoryData}" --output json >"$1"
}

# Refuse, before any write, an alarm that bootstrap-iam.sh has not already made
# the meter's alarm at this cap. Only that script replaces another definition,
# after it has proved the meter.
require_alarm() { # dir cap action-arn
    local reason
    aws cloudwatch describe-alarms --alarm-names "$alarm_name" --query MetricAlarms --output json >"$1/alarm.json" || return 1
    reason=$(python3 "$BREAKER_DIR/evidence.py" alarm "$1" "$2" "$3") || { echo "$reason" >&2; return 1; }
}

# An alarm acts only on a state change. From INSUFFICIENT_DATA, CloudWatch has
# to evaluate the meter's points again, and either answer is a change.
rearm_alarm() { # dir
    alarm_history "$1/before.json" || return 1
    aws cloudwatch set-alarm-state --alarm-name "$alarm_name" --state-value INSUFFICIENT_DATA --state-reason "re-armed by the operator"
}

alarm_facts() { # dir
    aws cloudwatch describe-alarms --alarm-names "$alarm_name" --query MetricAlarms --output json >"$1/alarm.json" &&
        alarm_history "$1/history.json"
}

# The published points and an independent price of the latest closed day.
spend_facts() { # dir
    local now start end response
    now=$(date +%s)
    aws cloudwatch get-metric-statistics --namespace deerflow --metric-name EstimatedDailyDollars --statistics Maximum \
        --period 60 --start-time "$((now - 600))" --end-time "$((now + 60))" --query Datapoints --output json >"$1/points.json" || return 1
    profile_arns "$1/arns.json" || return 1
    python3 "$BREAKER_DIR/spend.py" queries "$1/arns.json" >"$1/queries.json" || return 1
    response=$(python3 "$BREAKER_DIR/spend.py" window) || return 1
    read -r start end <<<"$response"
    aws cloudwatch get-metric-data --metric-data-queries "file://$1/queries.json" --start-time "$start" --end-time "$end" \
        --output json >"$1/response.json" || return 1
    python3 "$BREAKER_DIR/spend.py" price "$1/arns.json" "$1/response.json" >"$1/estimate" || [ $? = 2 ]
}

# Look until evidence.py says ready. Stop at once when it says stop, and after
# WAIT_TRIES looks, half a minute apart.
await_alarm() { # armed|reset dir cap action-arn
    local attempt status reason=""
    for ((attempt = 0; attempt < ${WAIT_TRIES:-30}; attempt++)); do
        [ "$attempt" = 0 ] || sleep 30
        alarm_facts "$2" || return 1
        [ "$1" = armed ] || spend_facts "$2" || return 1
        status=0
        reason=$(python3 "$BREAKER_DIR/evidence.py" "$1" "$2" "$3" "$4") || status=$?
        case $status in
        0) return 0 ;;
        2) ;;
        *)
            echo "${reason:-evidence.py failed}" >&2
            return 1
            ;;
        esac
    done
    echo "timed out: $reason" >&2
    return 1
}
