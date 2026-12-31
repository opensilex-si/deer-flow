"""Lambda for the spend alarm: deny model calls on the instance role.

The alarm invokes it on ALARM only. Writing the same inline policy twice has no
further effect. breaker-reset.sh removes it.
"""

import json
import os

import boto3

POLICY_NAME = "deerflow-breaker-deny"
DENY = {
    "Version": "2012-10-17",
    "Statement": [{"Effect": "Deny", "Action": "bedrock:InvokeModel*", "Resource": "*"}],
}


def handler(event, context, iam=None):
    iam = iam or boto3.client("iam")
    role = os.environ["ROLE_NAME"]
    iam.put_role_policy(RoleName=role, PolicyName=POLICY_NAME, PolicyDocument=json.dumps(DENY))
    print(f"put {POLICY_NAME} on {role}")
