"""Call every application profile, plain and streaming.

Prints `answers` when both calls work and `denied` when the breaker's explicit
deny refuses both. Anything else fails. Runs inside the Gateway container. Used
by the breaker check.
"""

import boto3
import yaml
from botocore.exceptions import ClientError

runtime = boto3.client("bedrock-runtime", region_name="us-east-1")
with open("config.yaml", encoding="utf-8") as handle:
    models = yaml.safe_load(handle)["models"]


def outcome(call, model_id: str) -> str:
    try:
        response = call(modelId=model_id, messages=[{"role": "user", "content": [{"text": "hi"}]}], inferenceConfig={"maxTokens": 64})
        for _ in response.get("stream", ()):
            pass
    except ClientError as error:
        if error.response["Error"]["Code"] != "AccessDeniedException" or "explicit deny" not in error.response["Error"]["Message"]:
            raise
        return "denied"
    return "answers"


for model in models:
    outcomes = {outcome(runtime.converse, model["model"]), outcome(runtime.converse_stream, model["model"])}
    print(f"MODEL {model['name']} {outcomes.pop() if len(outcomes) == 1 else 'mixed'}")
