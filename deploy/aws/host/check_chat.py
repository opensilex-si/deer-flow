"""One real run per model under the instance role, and one refused direct call.

Runs inside the Gateway container. Costs a few cents.
"""

import boto3
from botocore.exceptions import ClientError

from deerflow.client import DeerFlowClient

client = DeerFlowClient()
for model in ("claude-sonnet-5-6", "claude-haiku-5-5"):
    events = list(client.stream("List the files in your workspace with a tool, then answer done.", model_name=model))
    assert events[-1].type == "end", f"{model}: the stream did not end"
    tokens = events[-1].data["usage"]["output_tokens"]
    assert tokens > 0, f"{model}: no model output"
    used_tool = any(event.data.get("type") == "tool" for event in events if event.type == "messages-tuple")
    assert used_tool, f"{model}: no tool call"
    print(f"ok: {model} streamed to the end with a tool call, {tokens} output tokens")

try:
    boto3.client("bedrock-runtime", region_name="us-east-1").converse(
        modelId="us.anthropic.claude-haiku-5-5",
        messages=[{"role": "user", "content": [{"text": "hi"}]}],
        inferenceConfig={"maxTokens": 1},
    )
except ClientError as error:
    assert error.response["Error"]["Code"] == "AccessDeniedException", error
    print("ok: a direct system-profile call is refused")
else:
    raise SystemExit("FAIL: the role can call a system profile directly")
