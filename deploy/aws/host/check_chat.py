"""One real run per model through the Gateway, and one refused direct call.

Runs inside the Gateway container. Costs a few cents. It uses the HTTP API, so
that the run takes the path of a user's run.
"""

import json
import os
import secrets
import urllib.request

import boto3
from botocore.exceptions import ClientError

ORIGIN = os.environ.get("ORIGIN", "http://127.0.0.1:8001")
HEADERS = {
    "Content-Type": "application/json",
    "X-DeerFlow-Internal-Token": os.environ["DEER_FLOW_INTERNAL_AUTH_TOKEN"],
    "Cookie": "csrf_token=accept",
    "X-CSRF-Token": "accept",
}
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def send(path: str, body: dict | None = None):
    data = None if body is None else json.dumps(body).encode()
    return opener.open(urllib.request.Request(ORIGIN + path, data=data, headers=HEADERS), timeout=600)


def events(stream):
    name = None
    for line in stream:
        line = line.decode().rstrip("\r\n")
        if line.startswith("event: "):
            name = line[7:]
        elif line.startswith("data: "):
            yield name, json.loads(line[6:])


def text(content) -> str:
    if isinstance(content, str):
        return content
    return "".join(block.get("text", "") for block in content if isinstance(block, dict) and block.get("type") == "text")


for model in ("claude-sonnet-5-6", "claude-haiku-5-5"):
    with send("/api/threads", {}) as response:
        thread = json.load(response)["thread_id"]
    nonce = "accept" + secrets.token_hex(4)
    body = {
        "assistant_id": "lead_agent",
        "input": {"messages": [{"type": "human", "content": f"Run the shell command `echo {nonce}-$((6*7))` with your bash tool, then say in one sentence what it printed."}]},
        "context": {"model_name": model},
        "stream_mode": ["messages-tuple"],
        "on_disconnect": "cancel",
    }
    seen, chunks, ran = [], {}, False
    with send(f"/api/threads/{thread}/runs/stream", body) as stream:
        run_url = stream.headers["Content-Location"]
        for name, data in events(stream):
            seen.append(name)
            if name != "messages":
                continue
            message = data[0]
            if message.get("type") == "tool":
                # The shell computed 42, so the command ran in the sandbox.
                ran = ran or (message.get("status") != "error" and f"{nonce}-42" in text(message.get("content")))
            elif message.get("type") == "AIMessageChunk" and text(message.get("content")):
                chunks[message["id"]] = chunks.get(message["id"], 0) + 1
    # A refused model call ends the run in error with no `error` frame.
    with send(run_url) as response:
        run = json.load(response)
    assert run["status"] == "success" and "error" not in seen, f"{model}: the run failed: {run['status']}: {run.get('error')}"
    assert "end" in seen, f"{model}: the stream did not end"
    assert ran, f"{model}: no successful tool call"
    assert max(chunks.values(), default=0) >= 2, f"{model}: the answer did not arrive in pieces"
    print(f"ok: {model} streamed to the end with a tool call")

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
