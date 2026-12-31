#!/usr/bin/env python3
"""The spend alarm on the meter's estimate, as `put-metric-alarm` JSON."""

import argparse
import json

NAME = "deerflow-daily-spend"


def alarm(threshold: float, action_arn: str) -> dict:
    return {
        "AlarmName": NAME,
        "Namespace": "deerflow",
        "MetricName": "EstimatedDailyDollars",
        "Statistic": "Maximum",
        "Period": 300,
        "EvaluationPeriods": 1,
        "Threshold": threshold,
        "ComparisonOperator": "GreaterThanOrEqualToThreshold",
        # A silent meter trips the cutoff.
        "TreatMissingData": "breaching",
        "ActionsEnabled": True,
        "AlarmActions": [action_arn],
    }


def differences(described: dict, threshold: float, action_arn: str) -> list[str]:
    """Fields of a described alarm that are not what `alarm` would write."""
    wanted = {**alarm(threshold, action_arn), "OKActions": [], "InsufficientDataActions": []}
    wrong = [key for key, value in wanted.items() if described.get(key) != value]
    # Fields that would change what the alarm watches.
    return wrong + [key for key in ("Dimensions", "Metrics", "ExtendedStatistic") if described.get(key)]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--threshold", type=float, required=True)
    parser.add_argument("--action-arn", required=True)
    args = parser.parse_args()
    print(json.dumps(alarm(args.threshold, args.action_arn)))


if __name__ == "__main__":
    main()
