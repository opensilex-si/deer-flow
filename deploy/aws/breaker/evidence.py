#!/usr/bin/env python3
"""Decide, from fresh facts, whether the alarm is armed and spend is under the cap.

  evidence.py alarm <dir> <cap> <action-arn>    its definition, before any write
  evidence.py armed <dir> <cap> <action-arn>    and CloudWatch's evaluation of it
  evidence.py reset <dir> <cap> <action-arn>    and the published and repriced day

<dir> holds alarm.json, before.json and history.json (alarm history when the
re-arm began and now), and for `reset` points.json and estimate. Exit 0 when
ready, 2 to look again later, 1 when the denies must stay.
"""

import json
import sys
import time
from datetime import datetime
from pathlib import Path

import alarm

# A published point older than this says nothing about now.
MAX_AGE = 120


def _time(text: str) -> float:
    return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


def definition(described: dict | None, cap: float, action: str) -> str:
    wrong = alarm.differences(described or {}, cap, action)
    return f"the alarm is not the intended one ({', '.join(wrong)})" if wrong else ""


def _evaluated_ok(item: dict, since: float, cap: float) -> bool:
    """CloudWatch itself turned the alarm OK, from an evaluation after `since`.

    An operator's set-alarm-state carries no reason data about the new state.
    """
    state = json.loads(item.get("HistoryData") or "{}").get("newState", {})
    data = state.get("stateReasonData", {})
    return state.get("stateValue") == "OK" and "queryDate" in data and data.get("threshold") == cap and _time(data["queryDate"]) > since


def armed(described: dict | None, before: list, history: list, cap: float, action: str) -> tuple[str, str, float]:
    """(verdict, reason, time of the re-arm)."""
    wrong = definition(described, cap, action)
    if wrong:
        return "stop", wrong, 0
    seen = {(item["Timestamp"], item["HistorySummary"]) for item in before}
    fresh = [item for item in history if (item["Timestamp"], item["HistorySummary"]) not in seen]
    new = [(_time(item["Timestamp"]), item["HistorySummary"]) for item in fresh]
    if described["StateValue"] == "ALARM" or any(summary.endswith(" to ALARM") for _, summary in new):
        return "stop", "the alarm went to ALARM", 0
    rearmed = max((when for when, summary in new if summary.endswith(" to INSUFFICIENT_DATA")), default=None)
    if rearmed is None:
        return "wait", "the re-arm is not in the alarm history yet", 0
    if described["StateValue"] != "OK" or not any(_evaluated_ok(item, rearmed, cap) for item in fresh):
        return "wait", "CloudWatch has not evaluated the alarm to OK since the re-arm", 0
    return "ready", "", rearmed


def reset(described, before, history, points: list, estimate: float | None, cap: float, action: str, now: float) -> tuple[str, str]:
    verdict, reason, rearmed = armed(described, before, history, cap, action)
    if verdict != "ready":
        return verdict, reason
    fresh = sorted((_time(point["Timestamp"]), point["Maximum"]) for point in points)
    fresh = [point for point in fresh if point[0] > rearmed]
    if any(value >= cap for _, value in fresh):
        return "stop", f"the meter published {max(value for _, value in fresh)} dollars, not below {cap}"
    if not fresh or now - fresh[-1][0] > MAX_AGE:
        return "wait", f"no point from the last {MAX_AGE} seconds since the re-arm"
    if estimate is None:
        return "wait", "the metric data is incomplete"
    if estimate >= cap:
        return "stop", f"the last 24 hours cost {estimate} dollars, not below {cap}"
    return "ready", ""


def main() -> None:
    mode, directory, cap, action = sys.argv[1:]
    path = Path(directory)

    def read(name: str):
        return json.loads((path / name).read_text(encoding="utf-8"))

    described = (read("alarm.json") or [None])[0]
    if mode == "alarm":
        reason = definition(described, float(cap), action)
        print(reason, end="")
        sys.exit(1 if reason else 0)
    facts = described, read("before.json"), read("history.json")
    if mode == "armed":
        verdict, reason, _ = armed(*facts, float(cap), action)
    else:
        text = (path / "estimate").read_text(encoding="utf-8").strip()
        verdict, reason = reset(*facts, read("points.json"), float(text) if text else None, float(cap), action, time.time())
    if reason:
        print(reason)
    sys.exit({"ready": 0, "stop": 1, "wait": 2}[verdict])


if __name__ == "__main__":
    main()
