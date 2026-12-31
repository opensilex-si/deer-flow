"""Lambda, once a minute: publish the dollars of the last 24 hours.

It publishes nothing unless every series is complete, so the alarm sees missing
data. The point carries the end of its window, so that a retry cannot make an
old estimate look fresh.

With {"dry_run": {"start": s, "end": e}} it returns the token sums and dollars
of that window and publishes nothing.
"""

import json
import os
import time
from datetime import UTC, datetime

import boto3
import spend

NAMESPACE = "deerflow"
METRIC = "EstimatedDailyDollars"


def read(cloudwatch, ids: dict, start: int, end: int) -> dict:
    wanted = spend.queries(ids)
    request = {"MetricDataQueries": wanted, "StartTime": datetime.fromtimestamp(start, UTC), "EndTime": datetime.fromtimestamp(end, UTC)}
    results = []
    while True:
        page = cloudwatch.get_metric_data(**request)
        results += page["MetricDataResults"]
        if not page.get("NextToken"):
            return spend.collect(wanted, results)
        request["NextToken"] = page["NextToken"]


def handler(event, context, cloudwatch=None, now=None):
    cloudwatch = cloudwatch or boto3.client("cloudwatch")
    ids = json.loads(os.environ["MODEL_IDS"])
    dry = (event or {}).get("dry_run")
    start, end = (dry["start"], dry["end"]) if dry else spend.window(now or time.time())
    values = read(cloudwatch, ids, start, end)
    value = spend.dollars(values)
    if dry:
        return {"totals": spend.totals(values), "dollars": value}
    point = {"MetricName": METRIC, "Timestamp": datetime.fromtimestamp(end, UTC), "Value": value}
    cloudwatch.put_metric_data(Namespace=NAMESPACE, MetricData=[point])
    print(f"{METRIC} {value} for the day that ended at {end}")
    return {"dollars": value}
