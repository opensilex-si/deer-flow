#!/usr/bin/env python3
"""Print the arguments of `aws cloudwatch put-metric-alarm` as JSON.

The alarm estimates one day of model spend in dollars from the token counts of
both application inference profiles.
"""

import argparse
import json

# Dollars per million tokens, US geo profiles, AWS Price List API, 2026-12-30.
# Haiku cache prices are not listed there, so they use its input price.
PRICES = {
    "sonnet": {"InputTokenCount": 2.20, "OutputTokenCount": 11.0, "CacheReadInputTokenCount": 0.11, "CacheWriteInputTokenCount": 2.75},
    "haiku": {"InputTokenCount": 0.11, "OutputTokenCount": 0.55, "CacheReadInputTokenCount": 0.11, "CacheWriteInputTokenCount": 0.11},
}


def alarm(threshold: float, model_ids: dict[str, str], action_arn: str) -> dict:
    metrics, terms = [], []
    for model, prices in PRICES.items():
        for metric, price in prices.items():
            query_id = f"{model}_{metric[:-10].lower()}"
            metrics.append(
                {
                    "Id": query_id,
                    "ReturnData": False,
                    "MetricStat": {
                        "Metric": {"Namespace": "AWS/Bedrock", "MetricName": metric, "Dimensions": [{"Name": "ModelId", "Value": model_ids[model]}]},
                        "Period": 86400,
                        "Stat": "Sum",
                    },
                }
            )
            terms.append(f"FILL({query_id},0)*{price}")
    metrics.append({"Id": "dollars", "Expression": f"({'+'.join(terms)})/1000000", "Label": "estimated dollars per day", "ReturnData": True})
    return {
        "AlarmName": "deerflow-daily-spend",
        "ComparisonOperator": "GreaterThanThreshold",
        "Threshold": threshold,
        "EvaluationPeriods": 1,
        "TreatMissingData": "notBreaching",
        "AlarmActions": [action_arn],
        "Metrics": metrics,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--threshold", type=float, required=True)
    parser.add_argument("--sonnet-model-id", required=True)
    parser.add_argument("--haiku-model-id", required=True)
    parser.add_argument("--action-arn", required=True)
    args = parser.parse_args()
    ids = {"sonnet": args.sonnet_model_id, "haiku": args.haiku_model_id}
    print(json.dumps(alarm(args.threshold, ids, args.action_arn)))


if __name__ == "__main__":
    main()
