#!/usr/bin/env python3
"""Decide whether the metric data lets breaker-reset.sh remove the deny.

The alarm's `dollars` expression fills an empty series with zero, so only the
token series themselves show whether there is data.
"""

import json
import os
import sys


def refusal(queries: list, response: dict, cap: float, no_usage: bool) -> str | None:
    """Return why the deny stays, or None. Print the token series without data."""
    results: dict[str, list] = {}
    for result in response["MetricDataResults"]:
        results.setdefault(result["Id"], []).append(result)
    for query in queries:
        statuses = [result["StatusCode"] for result in results.get(query["Id"], [])]
        if not statuses or set(statuses) != {"Complete"}:
            return f"the metric data is incomplete ({query['Id']}: {', '.join(statuses) or 'absent'})"

    values = {name: [value for result in found for value in result["Values"]] for name, found in results.items()}
    series = [query["Id"] for query in queries if "MetricStat" in query]
    empty = [name for name in series if not values[name]]
    if empty:
        print(f"no datapoints in the last day: {' '.join(empty)}")
    estimates = values.get("dollars", [])
    if not all(estimate < cap for estimate in estimates):
        return f"the estimate for the last day is {max(estimates)} dollars, not below {cap}"
    if len(empty) == len(series):
        if not no_usage:
            return "there is no metric data for the last day. If there were no model calls, run with NO_USAGE=1"
    elif not estimates:
        return "there is token data but no estimate"
    return None


def main() -> None:
    queries, response, cap = sys.argv[1:]
    reason = refusal(json.loads(queries), json.loads(response), float(cap), os.environ.get("NO_USAGE") == "1")
    if reason:
        sys.exit(f"{reason}; the deny stays")


if __name__ == "__main__":
    main()
