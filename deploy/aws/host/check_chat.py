"""Two real runs per model through the Gateway, and the refused direct calls.

The first run makes a chain of tool calls, the second continues the same thread.
Runs inside the Gateway container. Costs about three dollars, most of it on Astra and Sonnet. It uses the HTTP API, so
that the run takes the path of a user's run.
"""

import json
import os
import secrets
import urllib.request

import boto3
import yaml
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


def run(thread: str, model: str, prompt: str) -> tuple[list, int]:
    """One run to its end: the tool messages, and the pieces of the longest answer."""
    body = {
        "assistant_id": "lead_agent",
        "input": {"messages": [{"type": "human", "content": prompt}]},
        "context": {"model_name": model},
        "stream_mode": ["messages-tuple"],
        "on_disconnect": "cancel",
    }
    seen, chunks, tools = [], {}, []
    with send(f"/api/threads/{thread}/runs/stream", body) as stream:
        run_url = stream.headers["Content-Location"]
        for name, data in events(stream):
            seen.append(name)
            if name != "messages":
                continue
            message = data[0]
            if message.get("type") == "tool":
                tools.append(message)
            elif message.get("type") == "AIMessageChunk" and text(message.get("content")):
                chunks[message["id"]] = chunks.get(message["id"], 0) + 1
    # A refused model call ends the run in error with no `error` frame.
    with send(run_url) as response:
        result = json.load(response)
    assert result["status"] == "success" and "error" not in seen, f"{model}: the run failed: {result['status']}: {result.get('error')}"
    assert "end" in seen, f"{model}: the stream did not end"
    return tools, max(chunks.values(), default=0)


with open("config.yaml", encoding="utf-8") as handle:
    models = yaml.safe_load(handle)["models"]

for model in (entry["name"] for entry in models):
    with send("/api/threads", {}) as response:
        thread = json.load(response)["thread_id"]
    nonce = "accept" + secrets.token_hex(4)
    prompt = (
        f"Use your bash tool five times, one command per call, each after you have read the result before. First run `echo {nonce}-$((6*7))`. "
        f"Each later command is `echo {nonce}-N`, where you work out N yourself: the number printed before, times 7, minus 3. Then say the last number in one sentence."
    )
    if model.startswith("claude"):
        # Enough history that a chat whose model has no declared context window
        # is compacted, which rewrites what Claude's thinking is bound to.
        prompt += "\n\nIgnore this filler: " + "alpha beta " * 4000
    tools, pieces = run(thread, model, prompt)
    # The shell computed 42, so the commands ran in the sandbox.
    ran = [message for message in tools if message.get("status") != "error" and f"{nonce}-" in text(message.get("content"))]
    assert any(f"{nonce}-42" in text(message.get("content")) for message in ran), f"{model}: no successful tool call"
    assert len(ran) >= 4, f"{model}: {len(ran)} successful tool calls, not four"
    assert pieces >= 1, f"{model}: no answer arrived"
    _, pieces = run(thread, model, "Now write the numbers from one to twenty in words.")
    assert pieces >= 2, f"{model}: the second turn did not stream an answer"
    print(f"ok: {model} streamed two turns to the end, the first with {len(ran)} tool calls")

runtime = boto3.client("bedrock-runtime", region_name="us-east-1")
for entry in models:
    base = entry["base_model_id"]
    # Bedrock may reject a bare foundation model before it asks IAM.
    for model_id, refusals in ((f"us.{base}", {"AccessDeniedException"}), (base, {"AccessDeniedException", "ValidationException"})):
        for call in (runtime.converse, runtime.converse_stream):
            try:
                call(modelId=model_id, messages=[{"role": "user", "content": [{"text": "hi"}]}], inferenceConfig={"maxTokens": 16})
            except ClientError as error:
                assert error.response["Error"]["Code"] in refusals, error
            else:
                raise SystemExit(f"FAIL: the role can call {model_id} directly")
    print(f"ok: direct calls past the profile of {entry['name']} are refused")
