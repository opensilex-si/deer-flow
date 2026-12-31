"""Lambda for the spend alarm: deny model calls on the instance role.

The alarm invokes it on ALARM only. Each trip writes its own inline policy, so
that breaker-reset.sh removes only the trips it saw. A retried invocation keeps
its request id and writes the same policy again.
"""

import json
import os

import boto3

POLICY_PREFIX = "deerflow-breaker-deny"
DENY = {
    "Version": "2012-10-17",
    "Statement": [{"Effect": "Deny", "Action": "bedrock:InvokeModel*", "Resource": "*"}],
}


def handler(event, context, iam=None):
    iam = iam or boto3.client("iam")
    role = os.environ["ROLE_NAME"]
    name = f"{POLICY_PREFIX}-{context.aws_request_id}"
    iam.put_role_policy(RoleName=role, PolicyName=name, PolicyDocument=json.dumps(DENY))
    print(f"put {POLICY_PREFIX} on {role} as {name}")
