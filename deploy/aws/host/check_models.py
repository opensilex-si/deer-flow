"""Call both application profiles once. Prints `answers` or `denied` for each.

Runs inside the Gateway container. Used by the breaker check.
"""

import boto3
import yaml
from botocore.exceptions import ClientError

runtime = boto3.client("bedrock-runtime", region_name="us-east-1")
with open("config.yaml", encoding="utf-8") as handle:
    models = yaml.safe_load(handle)["models"]
for model in models:
    try:
        runtime.converse(modelId=model["model"], messages=[{"role": "user", "content": [{"text": "hi"}]}], inferenceConfig={"maxTokens": 8})
    except ClientError as error:
        message = error.response["Error"]["Message"]
        if error.response["Error"]["Code"] != "AccessDeniedException" or "explicit deny" not in message:
            raise
        print(f"MODEL {model['name']} denied")
    else:
        print(f"MODEL {model['name']} answers")
