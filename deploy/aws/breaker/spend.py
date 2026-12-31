#!/usr/bin/env python3
"""Price one day of Bedrock use from the CloudWatch token metrics.

The meter Lambda, the reset and the release gate share this window and price.

As a command, with `ids` a JSON file {model key: application profile ARN}:
  spend.py window                     "start end" of the latest closed day
  spend.py queries <ids>              the get-metric-data queries
  spend.py price <ids> <response>     dollars, or exit 2 when data is incomplete
"""

import json
import sys
import time
from pathlib import Path

WINDOW = 86400
METRICS = {
    "input": "InputTokenCount",
    "output": "OutputTokenCount",
    "cache_read": "CacheReadInputTokenCount",
    "cache_write": "CacheWriteInputTokenCount",
}
# What counts towards the size of one request.
REQUEST_INPUT = ("input", "cache_read", "cache_write")


class Incomplete(Exception):
    pass


def models() -> list[dict]:
    here = Path(__file__).resolve().parent
    # The Lambda zip holds models.json beside this file, the repository one up.
    path = next(p for p in (here / "models.json", here.parent / "models.json") if p.is_file())
    return json.loads(path.read_text(encoding="utf-8"))["models"]


def window(now: float) -> tuple[int, int]:
    """The last 24 hours of whole UTC minutes."""
    end = int(now) // 60 * 60
    return end - WINDOW, end


def queries(ids: dict[str, str]) -> list[dict]:
    """Sums per token kind, and for long-context models the largest request.

    `ids` maps a model key to its application profile ARN or id.
    """
    result = []
    for model in models():
        dimension = [{"Name": "ModelId", "Value": ids[model["key"]].rsplit("/", 1)[-1]}]

        def query(name, kind, statistic):
            metric = {"Namespace": "AWS/Bedrock", "MetricName": METRICS[kind], "Dimensions": dimension}
            return {"Id": name, "MetricStat": {"Metric": metric, "Period": 60, "Stat": statistic}, "ReturnData": True}

        result += [query(f"{model['key']}_{kind}", kind, "Sum") for kind in METRICS]
        if "long" in model:
            result += [query(f"{model['key']}_{kind}_max", kind, "Maximum") for kind in REQUEST_INPUT]
    return result


def collect(wanted: list[dict], results: list[dict]) -> dict[str, list[float]]:
    """Values per query id from the results of every page, in page order.

    Raise unless every id is present and finished Complete. A complete series
    without data is zero use.
    """
    values: dict[str, list[float]] = {}
    status: dict[str, str] = {}
    for result in results:
        if result["StatusCode"] not in ("Complete", "PartialData"):
            raise Incomplete(f"{result['Id']}: {result['StatusCode']}")
        values.setdefault(result["Id"], []).extend(result["Values"])
        status[result["Id"]] = result["StatusCode"]
    unfinished = [query["Id"] for query in wanted if status.get(query["Id"]) != "Complete"]
    if unfinished:
        raise Incomplete(f"incomplete or absent: {' '.join(unfinished)}")
    return values


def totals(values: dict[str, list[float]]) -> dict[str, dict[str, float]]:
    return {model["key"]: {kind: sum(values[f"{model['key']}_{kind}"]) for kind in METRICS} for model in models()}


def dollars(values: dict[str, list[float]]) -> float:
    total = 0.0
    for model in models():
        prices = model["prices"]
        if "long" in model:
            # A request above the limit is billed long as a whole. The sum of
            # the maxima is never below the largest request.
            largest = sum(max(values[f"{model['key']}_{kind}_max"], default=0) for kind in REQUEST_INPUT)
            if largest > model["long"]["above_input_tokens"]:
                prices = model["long"]["prices"]
        total += sum(sum(values[f"{model['key']}_{kind}"]) * prices[kind] for kind in METRICS)
    return total / 1_000_000


def main() -> None:
    command, *arguments = sys.argv[1:]
    if command == "window":
        print(*window(time.time()))
        return
    ids_path, *rest = arguments
    wanted = queries(json.loads(Path(ids_path).read_text(encoding="utf-8")))
    if command == "queries":
        print(json.dumps(wanted))
        return
    response = json.loads(Path(rest[0]).read_text(encoding="utf-8"))
    try:
        print(repr(dollars(collect(wanted, response["MetricDataResults"]))))
    except Incomplete as error:
        print(f"the metric data is incomplete ({error})", file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
