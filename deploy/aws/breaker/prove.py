#!/usr/bin/env python3
"""Show that the deployed meter counts what the models report.

  prove.py proof <ids>   Ten small paid calls, once per meter build and profile
                         set. The meter's sums and dollars for their window must
                         equal the response usage, priced here separately.
  prove.py gate <ids>    A fresh scheduled point must equal the price of the
                         same 24 hours over the profiles in <ids>. No calls.

<ids> is a JSON file {model key: application profile ARN}. The batch is recorded
in /deerflow/meter-proof before it is sent, so that a rerun reads it again
instead of paying again. NEW_PROOF_BATCH=1 pays for another one.
"""

import hashlib
import json
import math
import os
import secrets
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path

import spend

FUNCTION = "deerflow-meter"
PARAMETER = "/deerflow/meter-proof"
# The batch is expected to cost about 0.07 dollars. It is not sent if its bound
# is above this.
CEILING_DOLLARS = 0.50
CALLS = 2
# Above every listed cache minimum (512 for Claude, 1024 for GPT).
PREFIX_WORDS = 1400
MAX_TOKENS = 64
# Tokens a provider may add around the text of a request. No provider publishes
# a figure; the most the probe of these models showed was under 200.
FRAMING_TOKENS = 1000
USAGE = {"input": "inputTokens", "output": "outputTokens", "cache_read": "cacheReadInputTokens", "cache_write": "cacheWriteInputTokens"}


def aws(*arguments: str) -> str:
    # One attempt: a retried call would be paid for and not be in the usage.
    result = subprocess.run(["aws", *arguments], capture_output=True, text=True, env={**os.environ, "AWS_MAX_ATTEMPTS": "1"})
    if result.returncode:
        sys.exit(f"aws {' '.join(arguments[:2])} failed: {result.stderr.strip()}")
    return result.stdout.strip()


def requests(ids: dict) -> dict[str, dict]:
    """The request of each model, sent CALLS times."""
    built = {}
    for model in spend.models():
        prefix = f"Reference {secrets.token_hex(8)}. " + "river stone " * (PREFIX_WORDS // 2)
        content = [{"text": prefix}]
        if model["config"]["provider"] == "anthropic":
            content.append({"cachePoint": {"type": "default"}})
        content.append({"text": "Answer with one word."})
        built[model["key"]] = {"modelId": ids[model["key"]], "messages": [{"role": "user", "content": content}], "inferenceConfig": {"maxTokens": MAX_TOKENS}}
    return built


def worst_cost(batch: dict[str, dict]) -> float:
    """Dollars if every call writes its whole input to cache and fills its output.

    A token of text holds at least one byte, so a request has no more input
    tokens than the bytes of its text, plus the provider's framing.
    """
    cost = 0.0
    for model in spend.models():
        content = batch[model["key"]]["messages"][0]["content"]
        tokens = sum(len(block.get("text", "").encode()) for block in content) + FRAMING_TOKENS
        cost += CALLS * (tokens * max(model["prices"]["input"], model["prices"]["cache_write"]) + MAX_TOKENS * model["prices"]["output"])
    return cost / 1_000_000


def price(usage: dict) -> float:
    """The response usage at short prices, apart from the meter's own formula."""
    cost = 0.0
    for model in spend.models():
        for kind, rate in model["prices"].items():
            cost += usage[model["key"]][kind] * rate / 1e6
    return cost


def send_batch(batch: dict[str, dict]) -> dict:
    usage = {}
    for key, request in batch.items():
        total = dict.fromkeys(USAGE, 0)
        for _ in range(CALLS):
            reply = json.loads(aws("bedrock-runtime", "converse", "--cli-input-json", json.dumps(request), "--output", "json"))
            for kind, name in USAGE.items():
                total[kind] += reply["usage"].get(name) or 0
        usage[key] = total
        print(f"called {key}: {total}")
    return usage


def record() -> dict:
    text = aws("ssm", "get-parameters", "--names", PARAMETER, "--query", "Parameters[0].Value", "--output", "text")
    return {} if text in ("", "None") else json.loads(text)


def save(value: dict) -> None:
    aws("ssm", "put-parameter", "--name", PARAMETER, "--value", json.dumps(value, separators=(",", ":")), "--type", "String", "--overwrite")


def meter(start: int, end: int) -> dict:
    with tempfile.TemporaryDirectory() as directory:
        out = Path(directory) / "out.json"
        payload = json.dumps({"dry_run": {"start": start, "end": end}})
        status = json.loads(aws("lambda", "invoke", "--function-name", FUNCTION, "--cli-binary-format", "raw-in-base64-out", "--payload", payload, "--output", "json", str(out)))
        answer = json.loads(out.read_text(encoding="utf-8"))
    if status.get("FunctionError"):
        return {"error": answer.get("errorMessage", answer)}
    return answer


def wait(what: str, check) -> None:
    for attempt in range(int(os.environ.get("WAIT_TRIES", "30"))):
        if attempt:
            time.sleep(30)
        problem = check()
        if not problem:
            return
    sys.exit(f"{what} not shown: {problem}")


def proof(ids: dict) -> None:
    build = aws("lambda", "get-function-configuration", "--function-name", FUNCTION, "--query", "CodeSha256", "--output", "text")
    identity = hashlib.sha256(json.dumps([build, ids], sort_keys=True).encode()).hexdigest()
    saved = record()
    again = os.environ.get("NEW_PROOF_BATCH") == "1"
    if saved.get("identity") == identity and not again:
        if saved.get("proved"):
            print("the deployed meter was proved before; no paid call")
            return
        if "usage" not in saved:
            sys.exit("a paid batch started and was not recorded to its end. Another one needs the owner's go: NEW_PROOF_BATCH=1")
    else:
        batch = requests(ids)
        cost = worst_cost(batch)
        if cost > CEILING_DOLLARS:
            sys.exit(f"the proof batch could cost {cost:.3f} dollars, above the ceiling of {CEILING_DOLLARS:.2f}")
        print(f"sending {CALLS * len(batch)} paid calls, expected about 0.07 dollars, bounded at {cost:.3f}")
        saved = {"identity": identity, "start": int(time.time())}
        save(saved)
        usage = send_batch(batch)
        saved.update(end=int(time.time()), usage=usage)
        save(saved)

    usage = saved["usage"]
    unseen = [f"{key} {kind}" for key, kinds in usage.items() for kind, count in kinds.items() if count <= 0]
    if unseen:
        sys.exit(f"the batch shows no {', '.join(unseen)}, so it proves nothing. Another one needs the owner's go: NEW_PROOF_BATCH=1")
    start, end = saved["start"] // 60 * 60, (saved["end"] // 60 + 2) * 60
    expected = price(usage)

    def matches():
        answer = meter(start, end)
        if "error" in answer:
            return f"the meter failed: {answer['error']}"
        if answer["totals"] != usage or not math.isclose(answer["dollars"], expected, rel_tol=1e-9):
            return f"the meter counts {answer['totals']} and {answer['dollars']} dollars for the batch of {usage} and {expected}. If other calls ran in that minute, another batch needs the owner's go: NEW_PROOF_BATCH=1"
        return None

    wait("the proof is", matches)
    save({**saved, "proved": True})
    print(f"proved: the meter counts the batch exactly, {expected:.6f} dollars")


def gate(ids: dict) -> None:
    wanted = spend.queries(ids)

    def matches():
        now = int(time.time())
        points = json.loads(
            aws("cloudwatch", "get-metric-statistics", "--namespace", "deerflow", "--metric-name", "EstimatedDailyDollars", "--statistics", "Maximum",
                "--period", "60", "--start-time", str(now - 600), "--end-time", str(now + 60), "--query", "Datapoints", "--output", "json")
        )  # fmt: skip
        if not points:
            return "the meter has published nothing in ten minutes"
        newest = max(points, key=lambda point: point["Timestamp"])
        end = int(datetime.fromisoformat(newest["Timestamp"].replace("Z", "+00:00")).astimezone(UTC).timestamp())
        if now - end > 180:
            return "the newest published point is stale"
        response = json.loads(aws("cloudwatch", "get-metric-data", "--metric-data-queries", json.dumps(wanted), "--start-time", str(end - spend.WINDOW), "--end-time", str(end), "--output", "json"))
        try:
            expected = spend.dollars(spend.collect(wanted, response["MetricDataResults"]))
        except spend.Incomplete as error:
            return f"the metric data is incomplete ({error})"
        if not math.isclose(newest["Maximum"], expected, rel_tol=1e-9, abs_tol=1e-9):
            return f"the meter published {newest['Maximum']} dollars, and the five profiles cost {expected}"
        print(f"the scheduled meter agrees: {expected:.6f} dollars in the last 24 hours")
        return None

    wait("the scheduled publication is", matches)


def main() -> None:
    command, path = sys.argv[1:]
    {"proof": proof, "gate": gate}[command](json.loads(Path(path).read_text(encoding="utf-8")))


if __name__ == "__main__":
    main()
