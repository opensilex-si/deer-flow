#!/usr/bin/env python3
"""Check the IAM policies with the AWS simulator. Read-only; changes nothing.

Runs `validate-policy` and every case in policies/cases.json. Uses the AWS CLI
with whatever credentials and AWS_PROFILE are set. No account values are needed.
"""

import json
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ACCOUNT = "111122223333"
PROFILE = f"arn:aws:bedrock:us-east-1:{ACCOUNT}:application-inference-profile"
DENY = {"Version": "2012-10-17", "Statement": [{"Effect": "Deny", "Action": "bedrock:InvokeModel*", "Resource": "*"}]}
# The simulator needs to know that this key holds a list.
LIST_KEYS = {"aws:TagKeys"}


def policies() -> dict[str, str]:
    instance = (HERE / "policies" / "instance.template.json").read_text(encoding="utf-8")
    for name, value in {"__ACCOUNT__": ACCOUNT, "__SONNET_PROFILE_ARN__": f"{PROFILE}/SONNET_ID", "__HAIKU_PROFILE_ARN__": f"{PROFILE}/HAIKU_ID"}.items():
        instance = instance.replace(name, value)
    return {"deploy": (HERE / "policies" / "deploy.json").read_text(encoding="utf-8"), "instance": instance}


def aws(*arguments: str) -> dict:
    return json.loads(subprocess.check_output(["aws", "--region", "us-east-1", "--output", "json", *arguments]))


def main() -> int:
    documents = policies()
    failures = 0
    for name, document in documents.items():
        for finding in aws("accessanalyzer", "validate-policy", "--policy-type", "IDENTITY_POLICY", "--policy-document", document)["findings"]:
            print(f"{name}: {finding['findingType']} {finding['issueCode']}")
            failures += 1
    cases = json.loads((HERE / "policies" / "cases.json").read_text(encoding="utf-8"))
    for case in cases:
        name, _, breaker = case["policy"].partition("+")
        arguments = ["iam", "simulate-custom-policy", "--policy-input-list", documents[name]]
        if breaker:
            arguments.append(json.dumps(DENY))
        arguments += ["--action-names", case["action"], "--resource-arns", case["resource"]]
        if case["context"]:
            arguments.append("--context-entries")
            arguments += [f"ContextKeyName={key},ContextKeyValues={value},ContextKeyType={'stringList' if key in LIST_KEYS else 'string'}" for key, value in case["context"].items()]
        decision = aws(*arguments)["EvaluationResults"][0]["EvalDecision"]
        if (decision == "allowed") != case["allowed"]:
            print(f"MISMATCH {case['policy']} {case['action']} {case['resource']} {case['context']}: {decision}")
            failures += 1
    print(f"{len(cases)} cases, {failures} failures")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
