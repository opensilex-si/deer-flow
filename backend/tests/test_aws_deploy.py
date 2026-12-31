"""The AWS deployment under deploy/aws: model config, guards, policies and compose."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import http.client
import importlib.util
import json
import os
import re
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
import threading
from datetime import UTC, datetime
from fnmatch import fnmatchcase
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from botocore.client import BaseClient
from langchain.agents import create_agent
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import StructuredTool
from langgraph.checkpoint.memory import InMemorySaver

from deerflow.agents.lead_agent.agent import build_middlewares, make_lead_agent
from deerflow.agents.middlewares import dynamic_context_middleware
from deerflow.agents.thread_state import ThreadState
from deerflow.community.aio_sandbox import network_proxy
from deerflow.config.app_config import AppConfig, reset_app_config, set_app_config
from deerflow.config.prompt_overlay import PromptOverlay
from deerflow.config.subagents_config import SubagentsAppConfig
from deerflow.models import create_chat_model

REPO_ROOT = Path(__file__).resolve().parents[2]
AWS = REPO_ROOT / "deploy" / "aws"
# The deploy scripts import their neighbours by name.
sys.path[:0] = [str(AWS), str(AWS / "breaker")]

import alarm as spend_alarm  # noqa: E402
import evidence  # noqa: E402
import meter  # noqa: E402
import registry  # noqa: E402
import spend  # noqa: E402


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"aws_deploy_{Path(name).name}", AWS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


render_config = _load("render_config")
MODELS = registry.registry()["models"]
KEYS = [model["key"] for model in MODELS]
NAMES = [model["name"] for model in MODELS]
APP = "arn:aws:bedrock:us-east-1:111122223333:application-inference-profile"
ARNS = {key: f"{APP}/{key}" for key in KEYS}


def _rendered(arns=ARNS) -> str:
    return render_config.render((REPO_ROOT / "config.example.yaml").read_text(encoding="utf-8"), (AWS / "config.overlay.yaml").read_text(encoding="utf-8"), {"ALLOWED_EMAIL_DOMAIN": "corp.example"}, arns)


def test_render_refuses_a_missing_profile():
    with pytest.raises(ValueError, match="no profile ARN for: kimi"):
        _rendered({key: arn for key, arn in ARNS.items() if key != "kimi"})


posix = pytest.mark.skipif(os.name == "nt", reason="host scripts are bash")

BAD_DOMAINS = [None, "", " ", "corp", "a@corp.example", "[corp.example]", "corp.example other.example", "corp.example\n- other.example"]
# A DNS name has at most 253 characters in its written form (RFC 1035).
LONGEST_DOMAIN = ".".join(["a" * 63] * 3 + ["a" * 61])
# Every label is legal; only the whole name is one character too long.
TOO_LONG_DOMAIN = LONGEST_DOMAIN + "a"
BAD_DOMAINS.append(TOO_LONG_DOMAIN)


@pytest.mark.parametrize("domain", BAD_DOMAINS)
def test_render_refuses_a_missing_or_malformed_email_domain(domain):
    values = {} if domain is None else {"ALLOWED_EMAIL_DOMAIN": domain}
    overlay = (AWS / "config.overlay.yaml").read_text(encoding="utf-8")
    with pytest.raises(ValueError, match="ALLOWED_EMAIL_DOMAIN"):
        render_config.render("{}", overlay, values, ARNS)


def test_render_accepts_the_longest_email_domain():
    overlay = (AWS / "config.overlay.yaml").read_text(encoding="utf-8")
    assert LONGEST_DOMAIN in render_config.render("{}", overlay, {"ALLOWED_EMAIL_DOMAIN": LONGEST_DOMAIN}, ARNS)


@posix
@pytest.mark.parametrize(("domain", "accepted"), [(domain, False) for domain in BAD_DOMAINS] + [("corp.example", True), (LONGEST_DOMAIN, True)])
def test_setup_checks_the_email_domain_before_it_touches_the_volume(tmp_path, domain, accepted):
    scripts = tmp_path / "deploy" / "aws"
    shutil.copytree(AWS, scripts, ignore=shutil.ignore_patterns("site.env", "__pycache__"))
    reached = tmp_path / "volume"
    (scripts / "host" / "prepare-volume.sh").write_text(f'touch "{reached}"\nexit 17\n', encoding="utf-8")
    env = {key: value for key, value in os.environ.items() if key != "ALLOWED_EMAIL_DOMAIN"}
    if domain is not None:
        env["ALLOWED_EMAIL_DOMAIN"] = domain
    result = subprocess.run(["bash", str(scripts / "host" / "setup.sh"), "vol-fixture"], env=env, capture_output=True, text=True, timeout=60)
    assert reached.exists() == accepted, result.stderr
    assert (result.returncode == 17) == accepted
    assert accepted or "ALLOWED_EMAIL_DOMAIN" in result.stderr


def test_setup_gives_the_deploy_settings_to_the_renderer(tmp_path):
    _stub(tmp_path, "python3", 'printf "%s\\n" "$@"')
    script = (AWS / "host" / "setup.sh").read_text(encoding="utf-8")
    command = re.search(r'^python3 "\$REPO/deploy/aws/render_config\.py"(?:.*\\\n)*.*$', script, re.MULTILINE)[0]
    env = {**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}", "REPO": str(tmp_path), "model_arns": "{}", "ALLOWED_EMAIL_DOMAIN": "corp.example", "KNOWLEDGE_REPO": "acme/knowledge"}
    result = subprocess.run(["bash", "-c", "set -euo pipefail\n" + command], env=env, capture_output=True, text=True, timeout=60)
    assert "--set\nALLOWED_EMAIL_DOMAIN=corp.example\n" in result.stdout, result.stderr
    assert "--set\nKNOWLEDGE_REPO=acme/knowledge\n" in result.stdout, result.stderr


def test_every_bedrock_model_constructs_offline_with_shared_admission(tmp_path, monkeypatch):
    calls: list[str] = []

    def record(client, operation, params):
        calls.append(operation)
        raise AssertionError(f"construction must not call AWS: {operation}")

    monkeypatch.setattr(BaseClient, "_make_api_call", record)
    monkeypatch.delenv("AWS_BEARER_TOKEN_BEDROCK", raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test")
    path = tmp_path / "config.yaml"
    path.write_text(_rendered(), encoding="utf-8")
    config = AppConfig.from_file(str(path))

    assert [model.name for model in config.models] == ["claude-sonnet-5-6", "claude-haiku-5-5", "gpt-6.2-sol", "gpt-6.2-astra", "kimi-k3.1"]
    models = [create_chat_model(model.name, app_config=config, attach_tracing=False) for model in config.models]

    assert calls == []
    assert [model.model_id for model in models] == list(ARNS.values())
    assert [model.max_tokens for model in models] == [8192] * 5
    # SDK retries would skip the request limit, so admission turns them off.
    assert [model.client.meta.config.retries["total_max_attempts"] for model in models] == [1] * 5
    assert len({id(model.rate_limiter) for model in models}) == 1
    assert config.token_budget.enabled and config.token_budget.max_tokens == 1_000_000
    # The library would turn streaming off for models it does not list.
    assert [model.disable_streaming for model in models] == [False] * 5
    assert config.sandbox.network.mode == "allowlist"
    assert config.auth.local.allow_registration is False
    assert config.auth.local.allowed_email_domains == ["corp.example"]
    # Each sandbox may use 2 CPUs and 2 GB, on hosts with 4 or 8 vCPU.
    assert config.sandbox.replicas == 2
    assert "@sha256:" in config.sandbox.image


@pytest.mark.parametrize(
    ("name", "fields"),
    [
        ("gpt-6.2-sol", {"reasoning": {"effort": "medium"}}),
        ("gpt-6.2-astra", {"reasoning": {"effort": "medium"}}),
        ("kimi-k3.1", {"reasoning_effort": "medium"}),
    ],
)
@pytest.mark.parametrize("requested_effort", [None, "high"])
def test_a_new_model_streams_and_sends_its_fixed_reasoning_effort(tmp_path, monkeypatch, name, fields, requested_effort):
    _requests_sent_to_bedrock(monkeypatch, tmp_path)
    sent = []

    def record(client, operation, params):
        sent.append((operation, params))
        raise RuntimeError("recorded")

    monkeypatch.setattr(BaseClient, "_make_api_call", record)
    extra = {"reasoning_effort": requested_effort} if requested_effort else {}
    model = create_chat_model(name, app_config=AppConfig.from_file(os.environ["DEER_FLOW_CONFIG_PATH"]), attach_tracing=False, **extra)

    with pytest.raises(Exception, match="recorded"):
        list(model.stream("hi"))

    ((operation, request),) = sent
    assert operation == "ConverseStream"
    assert request["inferenceConfig"]["maxTokens"] == 8192
    assert request["additionalModelRequestFields"] == fields


def _requests_sent_to_bedrock(monkeypatch, tmp_path):
    """The rendered config, with every Bedrock request recorded and refused."""
    sent: list[dict] = []

    def record(client, operation, params):
        sent.append(params)
        raise RuntimeError("recorded")

    monkeypatch.setattr(BaseClient, "_make_api_call", record)
    monkeypatch.delenv("AWS_BEARER_TOKEN_BEDROCK", raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test")
    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path / "home"))
    path = tmp_path / "config.yaml"
    path.write_text(_rendered(), encoding="utf-8")
    monkeypatch.setenv("DEER_FLOW_CONFIG_PATH", str(path))
    reset_app_config()
    return sent


def _tool_specs(request: dict) -> dict[str, dict]:
    return {tool["toolSpec"]["name"]: tool["toolSpec"] for tool in request["toolConfig"]["tools"]}


def _assert_bedrock_accepts(specs: dict[str, dict]) -> None:
    refused = {name: sorted(spec["inputSchema"]["json"].keys() & {"oneOf", "anyOf", "allOf", "not"}) for name, spec in specs.items()}
    assert {name: keys for name, keys in refused.items() if keys} == {}


@pytest.mark.parametrize(("model", "options"), [("claude-sonnet-5-6", {}), ("claude-haiku-5-5", {"subagent_enabled": True, "is_plan_mode": True})])
def test_no_lead_agent_tool_schema_is_refused_by_bedrock(tmp_path, monkeypatch, model, options):
    sent = _requests_sent_to_bedrock(monkeypatch, tmp_path)
    context = {"thread_id": "t1", "model_name": model, **options}
    agent = make_lead_agent({"configurable": context})

    # The agent turns the refused request into an error message.
    for _ in agent.stream({"messages": [("human", "hi")]}, {"configurable": context}, context=context, stream_mode="messages"):
        pass

    specs = _tool_specs(sent[0])
    _assert_bedrock_accepts(specs)
    # The tool is still offered, with every argument and the rule between them.
    edit = specs["str_replace"]
    assert {"path", "old_str", "new_str", "edits"} <= edit["inputSchema"]["json"]["properties"].keys()
    assert "Use either old_str and new_str, or edits" in edit["description"]
    assert '"required": ["edits"]' in edit["description"]


@pytest.mark.parametrize("keyword", ["oneOf", "anyOf", "allOf"])
def test_a_tool_added_later_keeps_the_arguments_of_its_branches(tmp_path, monkeypatch, keyword):
    sent = _requests_sent_to_bedrock(monkeypatch, tmp_path)
    schema = {
        "$defs": {"ById": {"type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"]}},
        keyword: [{"$ref": "#/$defs/ById"}, {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}],
    }
    original = json.loads(json.dumps(schema))
    tool = StructuredTool(name="mcp_find", description="Find one record.", args_schema=schema, func=lambda **kwargs: "")
    model = create_chat_model("claude-sonnet-5-6", app_config=AppConfig.from_file(str(tmp_path / "config.yaml")), attach_tracing=False)

    with pytest.raises(RuntimeError, match="recorded"):
        model.bind_tools([tool]).invoke("hi")

    specs = _tool_specs(sent[0])
    _assert_bedrock_accepts(specs)
    sent_schema = specs["mcp_find"]["inputSchema"]["json"]
    assert sent_schema["type"] == "object"
    assert sent_schema["properties"] == {"id": {"type": "integer"}, "name": {"type": "string"}}
    # Only `allOf` demands the arguments of every branch.
    assert sorted(sent_schema.get("required", [])) == (["id", "name"] if keyword == "allOf" else [])
    assert keyword in specs["mcp_find"]["description"]
    assert tool.args_schema == original


# ── Claude thinking blocks ──────────────────────────────────────────────────
# Claude binds a thinking block to everything sent before it, and refuses a
# request in which that content changed.

CLAUDE = ["claude-sonnet-5-6", "claude-haiku-5-5"]


def _claude_chat(monkeypatch, tmp_path, name, turns, days=(1, 1), **summarization):
    """Every request of one chat through the real lead chain, with each model call answered as Claude does with thinking."""
    _requests_sent_to_bedrock(monkeypatch, tmp_path)
    sent: list[dict] = []
    wanted = iter([step < calls for calls in turns for step in range(calls + 1)])

    def answer(client, operation, params):
        assert operation == "Converse"
        sent.append(json.loads(json.dumps(params, default=str)))
        content = [{"text": "ok"}]
        if "toolConfig" in params:
            step = len(sent)
            content = [{"reasoningContent": {"reasoningText": {"text": "hm", "signature": f"signature-{step}"}}}]
            content.append({"toolUse": {"toolUseId": f"call-{step}", "name": "fetch_document", "input": {"number": step}}} if next(wanted) else {"text": "done"})
        return {"output": {"message": {"role": "assistant", "content": content}}, "stopReason": "end_turn", "usage": {"inputTokens": 1, "outputTokens": 1, "totalTokens": 2}, "metrics": {"latencyMs": 1}}

    monkeypatch.setattr(BaseClient, "_make_api_call", answer)
    config = AppConfig.from_file(str(tmp_path / "config.yaml"))
    for model in config.models:
        model.request_admission = None  # its 20 requests a minute would stall the chat
    for key, value in summarization.items():
        setattr(config.summarization, key, value)
    set_app_config(config)
    agent = create_agent(
        model=create_chat_model(name, app_config=config, attach_tracing=False),
        tools=[StructuredTool.from_function(lambda number: f"document {number}: " + "alpha beta gamma delta " * 480, name="fetch_document", description="Fetch a document.")],
        middleware=build_middlewares(config={"configurable": {}}, model_name=name, app_config=config, memory_enabled=False, owns_agent_skill_projection=False),
        state_schema=ThreadState,
        system_prompt="Answer from the documents.",
        checkpointer=InMemorySaver(),
    )

    async def chat():
        for turn in range(len(turns)):
            monkeypatch.setattr(dynamic_context_middleware, "_format_current_date", lambda turn=turn: f"2026-03-0{days[turn]}, Monday")
            context = {"thread_id": "t1", "run_id": f"run-{turn}", "app_config": config}
            await agent.ainvoke({"messages": [HumanMessage(content=[{"type": "text", "text": f"question {turn}"}], id=f"question-{turn}")]}, {"configurable": {"thread_id": "t1"}}, context=context)

    asyncio.run(chat())
    return sent


def _content_before_each_thinking_block(request: dict) -> dict[str, list]:
    before = [request.get("system"), request["toolConfig"]]
    found = {}
    for message in request["messages"]:
        for block in message["content"]:
            if "reasoningContent" in block:
                found[block["reasoningContent"]["reasoningText"]["signature"]] = list(before)
            before.append((message["role"], block))
    return found


@pytest.mark.parametrize("name", CLAUDE)
def test_a_long_claude_chat_keeps_the_content_before_each_thinking_block(tmp_path, monkeypatch, name):
    requests = [request for request in _claude_chat(monkeypatch, tmp_path, name, turns=[14, 4]) if "toolConfig" in request]

    assert len(requests) == 20
    first_seen: dict[str, list] = {}
    for number, request in enumerate(requests):
        for signature, before in _content_before_each_thinking_block(request).items():
            assert first_seen.setdefault(signature, before) == before, f"call {number} changed the content before {signature}"
    assert len(first_seen) == 19


# Compaction replaces old messages. A new day adds a date notice, which Bedrock
# takes with the system prompt, ahead of every message.
REWRITES = {"compaction": {"turns": [6], "max_trigger_tokens": 8000}, "new day": {"turns": [4, 1], "days": (1, 2)}}


@pytest.mark.parametrize("name", CLAUDE)
@pytest.mark.parametrize("rewrite", REWRITES)
def test_claude_drops_a_thinking_block_whose_history_was_rewritten(tmp_path, monkeypatch, name, rewrite):
    sent = _claude_chat(monkeypatch, tmp_path, name, **REWRITES[rewrite])

    before = [_content_before_each_thinking_block(request) for request in sent if "toolConfig" in request]
    assert any(later[signature] != earlier[signature] for earlier, later in zip(before, before[1:]) for signature in earlier.keys() & later.keys()), "nothing was rewritten"
    for request in sent:
        fields = request.get("additionalModelRequestFields")
        assert fields == {"thinking": {"type": "adaptive", "block_binding": {"prefix_mismatch_behavior": "drop_block"}}, "anthropic_beta": ["thinking-binding-controls-2026-08-01"]}


# ── Start guard and connector config ────────────────────────────────────────


def _signatures(request: dict) -> list[str]:
    return [block["reasoningContent"]["reasoningText"]["signature"] for message in request["messages"] for block in message["content"] if "reasoningContent" in block]


def _reasoning_models(monkeypatch, tmp_path):
    """The rendered models, each answering with reasoning signed in its own name."""
    sent = _requests_sent_to_bedrock(monkeypatch, tmp_path)
    config = AppConfig.from_file(str(tmp_path / "config.yaml"))
    names = {model.model: model.name for model in config.models}

    def answer(client, operation, params):
        sent.append(json.loads(json.dumps(params, default=str)))
        name = names[params["modelId"]]
        reasoning = {"text": "hm", "signature": f"signature-of-{name}"}
        usage = {"inputTokens": 1, "outputTokens": 1, "totalTokens": 2}
        if operation == "Converse":
            content = [{"reasoningContent": {"reasoningText": reasoning}}, {"text": f"answer of {name}"}]
            return {"output": {"message": {"role": "assistant", "content": content}}, "stopReason": "end_turn", "usage": usage, "metrics": {"latencyMs": 1}}
        events = [
            {"messageStart": {"role": "assistant"}},
            {"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"reasoningContent": {"text": reasoning["text"]}}}},
            {"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"reasoningContent": {"signature": reasoning["signature"]}}}},
            {"contentBlockStop": {"contentBlockIndex": 0}},
            {"contentBlockDelta": {"contentBlockIndex": 1, "delta": {"text": f"answer of {name}"}}},
            {"contentBlockStop": {"contentBlockIndex": 1}},
            {"messageStop": {"stopReason": "end_turn"}},
            {"metadata": {"usage": usage, "metrics": {"latencyMs": 1}}},
        ]
        return {"stream": iter(events)}

    monkeypatch.setattr(BaseClient, "_make_api_call", answer)
    for model in config.models:
        model.request_admission = None  # its 20 requests a minute would stall the chat
    set_app_config(config)
    return sent, lambda name: create_chat_model(name, app_config=config, attach_tracing=False)


@pytest.mark.parametrize("streamed", [False, True], ids=["invoked", "streamed"])
@pytest.mark.parametrize("other", ["claude-haiku-5-5", "gpt-6.2-sol", "gpt-6.2-astra", "kimi-k3.1"])
def test_a_switched_chat_sends_each_model_only_its_own_reasoning(tmp_path, monkeypatch, other, streamed):
    sent, model = _reasoning_models(monkeypatch, tmp_path)
    sonnet = "claude-sonnet-5-6"
    checkpointer = InMemorySaver()
    thread = {"configurable": {"thread_id": "t1"}}

    def ask(name):
        agent = create_agent(model=model(name), tools=[], checkpointer=checkpointer)
        chat = {"messages": [HumanMessage(content=f"question for {name}")]}
        if streamed:
            list(agent.stream(chat, thread, stream_mode="messages"))
        else:
            agent.invoke(chat, thread)
        return agent.get_state(thread).values["messages"]

    first = ask(sonnet)[-1]
    ask(other)
    ask(other)
    stored = ask(sonnet)

    assert _signatures(sent[1]) == []
    assert {"text": f"answer of {sonnet}"} in sent[1]["messages"][1]["content"]
    assert _signatures(sent[2]) == [f"signature-of-{other}"]
    assert _signatures(sent[3]) == [f"signature-of-{sonnet}"]
    assert stored[1] == first


@pytest.mark.parametrize(("name", "kept"), [("claude-sonnet-5-6", True), ("gpt-6.2-sol", False), ("gpt-6.2-astra", False), ("kimi-k3.1", False)])
def test_reasoning_with_no_recorded_model_goes_to_claude_only(tmp_path, monkeypatch, name, kept):
    sent, model = _reasoning_models(monkeypatch, tmp_path)
    thinking = {"type": "reasoning_content", "reasoning_content": {"text": "hm", "signature": "signature-of-no-record"}}
    history = [HumanMessage(content="hi"), AIMessage(content=[thinking, {"type": "text", "text": "hello"}]), HumanMessage(content="more")]

    model(name).invoke(history)

    assert _signatures(sent[0]) == (["signature-of-no-record"] if kept else [])
    assert history[1].content[0] == thinking


_REASONING = {"text": "marker", "signature": "signature-of-sonnet"}
_SNAKE = {"reasoning_content": {"reasoning_text": _REASONING}}
_CAMEL = {"reasoningContent": {"reasoningText": _REASONING}}
_TEXT = {"text": "visible answer"}
_GUARD = {"guardContent": {"text": {"text": "visible guard"}}}
_V1 = {"output_version": "v1", "model_provider": "bedrock_converse"}


def _wrapped(value: dict) -> dict:
    return {"type": "non_standard", "value": value}


def _tool_result(content: list) -> dict:
    return {"toolResult": {"toolUseId": "server-1", "content": content, "status": "success"}}


# Every place the adapter takes reasoning from: the stored block, what the model
# that wrote it is sent, what any other model is sent, and the message's metadata.
_REASONING_SHAPES = {
    "typed thinking": ({"type": "thinking", "thinking": "marker", "signature": "signature-of-sonnet"}, [_CAMEL], [], {}),
    "typed snake": ({"type": "reasoning_content", "reasoning_content": _REASONING}, [_CAMEL], [], {}),
    "typed camel": ({"type": "reasoning_content", "reasoningContent": _REASONING}, [_CAMEL], [], {}),
    "bare snake": (_SNAKE, [_CAMEL], [], {}),
    "bare camel": (_CAMEL, [_CAMEL], [], {}),
    "bare redacted": ({"reasoning_content": {"redacted_content": "marker"}}, [{"reasoningContent": {"redactedContent": "marker"}}], [], {}),
    "bare mixed snake": ({**_TEXT, **_SNAKE}, [{**_TEXT, **_CAMEL}], [_TEXT], {}),
    "bare mixed camel": ({**_CAMEL, **_TEXT}, [{**_CAMEL, **_TEXT}], [_TEXT], {}),
    "wrapped snake": (_wrapped(_SNAKE), [_CAMEL], [], {}),
    "wrapped camel": (_wrapped(_CAMEL), [_CAMEL], [], {}),
    "wrapped mixed snake": (_wrapped({**_TEXT, **_SNAKE}), [_TEXT, _CAMEL], [_TEXT], {}),
    "wrapped mixed camel": (_wrapped({**_CAMEL, **_TEXT}), [_CAMEL, _TEXT], [_TEXT], {}),
    "wrapped between siblings": (_wrapped({**_GUARD, **_SNAKE, **_TEXT}), [_GUARD, _CAMEL, _TEXT], [_GUARD, _TEXT], {}),
    "wrapped with an index": ({**_wrapped(_SNAKE), "index": 0}, [_CAMEL], [], {}),
    "bare with an index": ({**_SNAKE, "index": 0}, [{**_CAMEL, "index": 0}], [], {}),
    "other spelling of type": ({"type_": "thinking", "thinking": "marker", "signature": "signature-of-sonnet"}, [_CAMEL], [], {}),
    "typed tool result": (
        {"type": "server_tool_result", "tool_use_id": "server-1", "content": [_wrapped({**_TEXT, **_SNAKE})]},
        [_tool_result([_TEXT, _CAMEL])],
        [_tool_result([_TEXT])],
        {},
    ),
    "native tool result": ({"tool_result": {"tool_use_id": "server-1", "content": [_SNAKE, _TEXT], "status": "success"}}, [_tool_result([_CAMEL, _TEXT])], [_tool_result([_TEXT])], {}),
    "v1 reasoning": ({"type": "reasoning", "reasoning": "marker", "extras": {"signature": "signature-of-sonnet"}}, [_CAMEL], [], _V1),
    "v1 wrapped thinking": (_wrapped({"type": "thinking", "thinking": "marker", "signature": "signature-of-sonnet"}), [_CAMEL], [], _V1),
    "v1 wrapped mixed": (_wrapped({**_TEXT, **_SNAKE}), [{**_TEXT, **_CAMEL}], [_TEXT], _V1),
    "v1 wrapped twice": (_wrapped(_wrapped({**_TEXT, **_SNAKE})), [_TEXT, _CAMEL], [_TEXT], _V1),
    # The adapter sends no reasoning for this one, but the text has to survive.
    "text with a reasoning member": ({"type": "text", **_TEXT, **_SNAKE}, [_TEXT], [_TEXT], {}),
}
_TOOL_USE = {"toolUse": {"toolUseId": "call-1", "name": "fetch_document", "input": {}}}


def _tool_turn_sent(monkeypatch, tmp_path, name, block, transport, metadata=None) -> list[dict]:
    """The assistant content sent to `name` for a tool turn that Sonnet wrote as `block`."""
    sent, model = _reasoning_models(monkeypatch, tmp_path)
    fetch = StructuredTool.from_function(lambda: "document", name="fetch_document", description="Fetch a document.")
    author = model("claude-sonnet-5-6").base_model_id
    call = {"name": "fetch_document", "args": {}, "id": "call-1"}
    answer = AIMessage(content=[block], tool_calls=[call], response_metadata={"model_name": author, **(metadata or {})})
    history = [HumanMessage(content="hi"), answer, ToolMessage(content="document", tool_call_id="call-1")]
    stored = copy.deepcopy(history)
    destination = model(name).bind_tools([fetch])

    async def ask():
        if transport == "astream":
            async for _ in destination.astream(history):
                pass
        else:
            await destination.ainvoke(history)

    asyncio.run(ask())
    assert history == stored
    return sent[0]["messages"][1]["content"]


@pytest.mark.parametrize("transport", ["ainvoke", "astream"])
@pytest.mark.parametrize("name", ["claude-haiku-5-5", "kimi-k3.1"])
@pytest.mark.parametrize("shape", _REASONING_SHAPES)
def test_another_model_is_sent_everything_but_the_reasoning(tmp_path, monkeypatch, shape, name, transport):
    block, _, others, metadata = _REASONING_SHAPES[shape]

    assert _tool_turn_sent(monkeypatch, tmp_path, name, block, transport, metadata) == [*others, _TOOL_USE]


@pytest.mark.parametrize("transport", ["ainvoke", "astream"])
@pytest.mark.parametrize("shape", _REASONING_SHAPES)
def test_a_model_is_sent_its_own_reasoning_in_every_shape(tmp_path, monkeypatch, shape, transport):
    block, own, _, metadata = _REASONING_SHAPES[shape]

    assert _tool_turn_sent(monkeypatch, tmp_path, "claude-sonnet-5-6", block, transport, metadata) == [*own, _TOOL_USE]


def test_a_wrapped_value_that_is_not_an_object_does_not_stop_the_switch(tmp_path, monkeypatch):
    content = _tool_turn_sent(monkeypatch, tmp_path, "kimi-k3.1", {"type": "non_standard", "value": "note"}, "ainvoke")

    assert [next(iter(block)) for block in content] == ["toolUse"]


def _stub(directory: Path, name: str, body: str) -> None:
    path = directory / name
    path.write_text(f"#!/usr/bin/env bash\n{body}\n", encoding="utf-8")
    path.chmod(0o755)


# curl against the stack's own nginx. It redirects a GET for 127.0.0.1 to
# localhost, and curl -f without -L counts that 301 as success.
NGINX_CURL = """
case "$*" in
*//127.0.0.1:2026/*) code=301 body='<html>301 Moved Permanently</html>' ;;
*) code=${GATEWAY_STATUS:-200} body=$SETUP_STATUS ;;
esac
case "$*" in *http_code*) printf '%s' "$code" ;; *) echo "$body" ;; esac
"""


@pytest.fixture
def host(tmp_path):
    """A healthy host: mounted data volume, one admin, app up, Access required."""
    bin_dir, data, run_dir = tmp_path / "bin", tmp_path / "data", tmp_path / "run"
    bin_dir.mkdir()
    (data / "config").mkdir(parents=True)
    (data / "deer-flow" / "data").mkdir(parents=True)
    (data / "config" / ".deerflow-data").touch()
    database = data / "deer-flow" / "data" / "deerflow.db"
    with sqlite3.connect(database) as db:
        db.execute("create table users (system_role text)")
        db.execute("insert into users values ('admin')")
    _stub(bin_dir, "python3", f'exec "{sys.executable}" "$@"')
    _stub(bin_dir, "mountpoint", '[ "$MOUNTED" = 1 ]')
    _stub(bin_dir, "curl", NGINX_CURL)
    _stub(bin_dir, "sleep", "true")
    _stub(bin_dir, "aws", 'while [ "$1" != --name ]; do shift; done; name=${2#/deerflow/}; [ "$name" = "$EMPTY" ] || echo "value-$name"')
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "DATA_DIR": str(data),
        "RUN_DIR": str(run_dir),
        "TUNNEL_CONFIG": str(run_dir / "config.yml"),
        "WAIT_ATTEMPTS": "1",
        "MOUNTED": "1",
        "SETUP_STATUS": '{"needs_setup": false}',
        "EMPTY": "",
    }
    _host_script("cloudflared-config.sh", env, check=True)
    return env, data, database


def _host_script(name: str, env: dict, check: bool = False):
    return subprocess.run(["bash", str(AWS / "host" / name)], env=env, capture_output=True, text=True, check=check, timeout=60)


@pytest.mark.parametrize(
    ("status", "code", "passes"),
    [(403, "registration_disabled", True), (400, "email_already_exists", False), (201, None, False), (403, "other", False)],
)
def test_the_registration_check_passes_only_on_a_refusal(tmp_path, status, code, passes):
    received = []

    class Site(BaseHTTPRequestHandler):
        def do_POST(self):
            received.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
            self.send_response(status)
            self.end_headers()
            self.wfile.write(json.dumps({"detail": {"code": code}}).encode())

        def log_message(self, *args):
            pass

    database = tmp_path / "deerflow.db"
    with contextlib.closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("create table users (email text, system_role text)")
        connection.execute("insert into users values ('boss@example.test', 'admin')")
    with ThreadingHTTPServer(("127.0.0.1", 0), Site) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        command = [sys.executable, str(AWS / "host" / "check_register.py"), f"http://127.0.0.1:{server.server_port}", str(database)]
        result = subprocess.run(command, capture_output=True, text=True, timeout=60)
        server.shutdown()
    assert (result.returncode == 0) is passes, result.stderr
    # An existing address: a site that is still open cannot create an account from it.
    assert [(path, body["email"]) for path, body in received] == [("/api/v1/auth/register", "boss@example.test")]


def test_hand_over_serves_and_deletes_only_new_users_credential_files(tmp_path):
    spec = importlib.util.spec_from_file_location("hand_over", AWS / "host" / "hand_over.py")
    hand_over = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hand_over)
    home = tmp_path / "home"
    home.mkdir()
    wanted = home / "user_initial_credentials_00ff.txt"
    wanted.write_text("password: fake\n", encoding="utf-8")
    for other in (".jwt_secret", "admin_initial_credentials.txt"):
        (home / other).write_text("keep", encoding="utf-8")
    (home / "user_initial_credentials_aa.txt").symlink_to(home / ".jwt_secret")

    with hand_over.serve(home, port=0) as server:
        assert server.server_address[0] == "127.0.0.1"
        threading.Thread(target=server.serve_forever, daemon=True).start()

        def status(method, path):
            connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=30)
            connection.request(method, path)
            response = connection.getresponse()
            return response.status, response.read()

        for path in ("/", "/.jwt_secret", "/admin_initial_credentials.txt", "/user_initial_credentials_aa.txt", "/../home/.jwt_secret"):
            assert (status("GET", path)[0], status("DELETE", path)[0]) == (404, 404), path
        assert status("GET", f"/{wanted.name}") == (200, b"password: fake\n")
        assert wanted.exists()
        assert status("DELETE", f"/{wanted.name}")[0] == 204
        server.shutdown()
    assert not wanted.exists()
    assert sorted(path.name for path in home.iterdir()) == [".jwt_secret", "admin_initial_credentials.txt", "user_initial_credentials_aa.txt"]


@posix
def test_fetch_credential_saves_a_private_copy_before_it_deletes_the_server_one(tmp_path):
    spec = importlib.util.spec_from_file_location("hand_over", AWS / "host" / "hand_over.py")
    hand_over = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hand_over)
    server_home, mac_home = tmp_path / "server", tmp_path / "mac"
    server_home.mkdir()
    saved = mac_home / ".deerflow-credentials"
    saved.mkdir(parents=True)
    saved.chmod(0o755)
    name = "user_initial_credentials_0f.txt"
    (server_home / name).write_text("fixture\n", encoding="utf-8")
    # A retry finds the file of an earlier try, readable by others.
    (saved / name).write_text("stale\n", encoding="utf-8")
    (saved / name).chmod(0o644)
    # A tracing line in the operator's curl configuration would print the password.
    (mac_home / ".curlrc").write_text("trace-ascii = -\n", encoding="utf-8")

    with hand_over.serve(server_home, port=0) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        env = {**os.environ, "HOME": str(mac_home), "CURL_HOME": str(mac_home), "HAND_OVER_PORT": str(server.server_port)}

        def fetch(argument):
            return subprocess.run(["bash", str(AWS / "fetch-credential.sh"), argument], env=env, capture_output=True, text=True, timeout=60)

        result = fetch(name)
        assert result.returncode == 0, result.stderr
        assert (saved / name).read_text(encoding="utf-8") == "fixture\n"
        assert (saved.stat().st_mode & 0o777, (saved / name).stat().st_mode & 0o777) == (0o700, 0o600)
        assert not (server_home / name).exists()
        assert "fixture" not in result.stdout + result.stderr

        # A download that fails keeps the saved copy and leaves nothing behind.
        assert fetch(name).returncode != 0
        assert (saved / name).read_text(encoding="utf-8") == "fixture\n"
        assert [path.name for path in saved.iterdir()] == [name]
        assert fetch("../outside").returncode != 0
        server.shutdown()


@posix
def test_start_guard_accepts_a_healthy_host(host):
    env, _, _ = host
    result = _host_script("start-guard.sh", env)
    assert result.returncode == 0, result.stderr


def _no_marker(env, data, database):
    (data / "config" / ".deerflow-data").unlink()


def _empty_database(env, data, database):
    database.write_bytes(b"")


def _no_admin(env, data, database):
    with sqlite3.connect(database) as db:
        db.execute("delete from users")


def _edit_connector(env, data, database, change):
    path = Path(env["TUNNEL_CONFIG"])
    config = yaml.safe_load(path.read_text(encoding="utf-8"))
    change(config["ingress"][0]["originRequest"]["access"])
    path.write_text(yaml.safe_dump(config), encoding="utf-8")


@posix
@pytest.mark.parametrize(
    ("damage", "message"),
    [
        (lambda env, *_: env.update(MOUNTED="0"), "not a mounted volume"),
        (_no_marker, "no DeerFlow marker"),
        (_empty_database, "missing or empty"),
        (_no_admin, "no admin account"),
        (lambda env, *_: env.update(SETUP_STATUS=""), "does not answer"),
        (lambda env, *_: env.update(SETUP_STATUS='{"needs_setup": true}'), "first-time setup"),
        (lambda *args: _edit_connector(*args, lambda access: access.update(required=False)), "require an Access token"),
        (lambda *args: _edit_connector(*args, lambda access: access.update(audTag=[])), "require an Access token"),
        (lambda *args: _edit_connector(*args, lambda access: access.update(teamName="")), "require an Access token"),
    ],
)
def test_start_guard_refuses(host, damage, message):
    damage(*host)
    result = _host_script("start-guard.sh", host[0])
    assert result.returncode == 1
    assert message in result.stderr


@posix
def test_connector_config_refuses_an_empty_parameter(host):
    env = {**host[0], "EMPTY": "access-aud"}
    Path(env["TUNNEL_CONFIG"]).unlink()
    result = _host_script("cloudflared-config.sh", env)
    assert result.returncode == 1
    assert not Path(env["TUNNEL_CONFIG"]).exists()


@posix
@pytest.mark.parametrize(("status", "up"), [("200", True), ("204", False), ("301", False)])
def test_setup_reports_up_only_when_the_gateway_answers_200(tmp_path, status, up):
    (tmp_path / "deploy" / "aws" / "host").mkdir(parents=True)
    (tmp_path / "deploy" / "aws" / "host" / "compose.sh").write_text("true\n", encoding="utf-8")
    _stub(tmp_path, "curl", NGINX_CURL)
    # The end of setup.sh, from the start of the stack. The rest installs packages.
    tail = (AWS / "host" / "setup.sh").read_text(encoding="utf-8").partition("\nexport REPO\n")[2]
    env = {**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}", "REPO": str(tmp_path), "GATEWAY_STATUS": status, "SETUP_STATUS": ""}
    result = subprocess.run(["bash", "-c", "set -euo pipefail\n" + tail], env=env, capture_output=True, text=True, timeout=60)
    assert (result.returncode == 0, "DeerFlow is up" in result.stdout) == (up, up), result.stderr


# ── IAM policies ────────────────────────────────────────────────────────────
# A small evaluator for the features these policies use, so that the cases run
# offline. check_policies.py runs the same cases through the AWS simulator.

check_policies = _load("check_policies")


def _as_list(value):
    return value if isinstance(value, list) else [value]


def _allowed(documents: list[str], case: dict) -> bool:
    context = {"aws:userid": "me", **case["context"]}
    effects = set()
    for document in documents:
        for statement in json.loads(document)["Statement"]:
            if not any(fnmatchcase(case["action"].lower(), action.lower()) for action in _as_list(statement["Action"])):
                continue
            resources = [re.sub(r"\$\{([^}]+)\}", lambda match: context[match[1]], item) for item in _as_list(statement["Resource"])]
            if not any(fnmatchcase(case["resource"], resource) for resource in resources):
                continue
            matches = True
            for operator, keys in statement.get("Condition", {}).items():
                assert operator in {"StringEquals", "ArnEquals", "ForAllValues:StringEquals"}, f"unsupported operator {operator}"
                for key, expected in keys.items():
                    # ForAllValues holds for an absent key; the others do not.
                    absent = operator.startswith("ForAllValues")
                    matches &= context[key] in _as_list(expected) if key in context else absent
            if matches:
                effects.add(statement["Effect"])
    return "Allow" in effects and "Deny" not in effects


def _mismatches(documents: dict[str, str]) -> list[dict]:
    cases = json.loads((AWS / "policies" / "cases.json").read_text(encoding="utf-8"))
    wrong = []
    for case in cases:
        name, _, breaker = case["policy"].partition("+")
        chosen = [documents[name]] + ([json.dumps(check_policies.DENY)] if breaker else [])
        if _allowed(chosen, case) != case["allowed"]:
            wrong.append(case)
    return wrong


def test_policies_allow_and_refuse_as_listed():
    assert _mismatches(check_policies.policies()) == []


@pytest.mark.parametrize("name", ["deploy", "instance", "breaker-logs", "meter-logs"])
def test_policy_cases_catch_a_widened_policy(name):
    documents = check_policies.policies()
    widened = json.loads(documents[name])
    widened["Statement"].append({"Effect": "Allow", "Action": "*", "Resource": "*"})
    documents[name] = json.dumps(widened)
    assert any(not case["allowed"] for case in _mismatches(documents))


# ── Spend cutoff ────────────────────────────────────────────────────────────


def test_each_trip_denies_model_calls_under_its_own_policy_name(monkeypatch):
    handler = _load("breaker/handler")
    written = []

    class Iam:
        def put_role_policy(self, **kwargs):
            written.append(kwargs)

    monkeypatch.setenv("ROLE_NAME", "deerflow-instance")
    # Lambda keeps the request id when it retries one trip.
    for request in ("trip-1", "trip-1", "trip-2"):
        handler.handler({}, SimpleNamespace(aws_request_id=request), iam=Iam())

    assert [call["RoleName"] for call in written] == ["deerflow-instance"] * 3
    assert all(json.loads(call["PolicyDocument"]) == check_policies.DENY for call in written)
    names = [call["PolicyName"] for call in written]
    assert names[0] == names[1] != names[2]
    assert all(name.startswith("deerflow-breaker-deny-") for name in names)


def _uncovered(config_models: list[dict], policy: str, queries: list[dict]) -> list[str]:
    """Models the site offers that the role may not call or the meter does not count."""
    allowed = json.loads(policy)["Statement"][0]["Resource"]
    counted = {}
    for query in queries:
        stat = query["MetricStat"]
        if stat["Stat"] == "Sum":
            counted.setdefault(stat["Metric"]["Dimensions"][0]["Value"], set()).add(stat["Metric"]["MetricName"])
    return [model["name"] for model in config_models if model["model"] not in allowed or len(counted.get(model["model"].rsplit("/", 1)[-1], ())) != 4]


def test_every_offered_model_is_permitted_and_metered():
    offered = yaml.safe_load(_rendered())["models"]
    profiles = {model["key"]: {"arn": ARNS[model["key"]], "models": [f"arn:aws:bedrock:us-east-1::foundation-model/{registry.base_model(model['source'])}"]} for model in MODELS}
    policy = registry.instance_policy("111122223333", profiles)
    queries = spend.queries(ARNS)

    assert len(offered) == 5 and _uncovered(offered, policy, queries) == []
    sixth = {"name": "sixth", "model": f"{APP}/sixth"}
    assert _uncovered([*offered, sixth], policy, queries) == ["sixth"]


def test_a_profile_that_copies_another_model_gets_no_policy():
    profiles = {model["key"]: {"arn": ARNS[model["key"]], "models": ["arn:aws:bedrock:us-east-1::foundation-model/anthropic.claude-haiku-5-5"]} for model in MODELS}
    with pytest.raises(ValueError, match="does not copy"):
        registry.instance_policy("111122223333", profiles)


# Dollars for a million tokens of one kind, worked out from the price list.
SHORT_PRICES = {
    "sonnet": {"input": 2.20, "output": 11.00, "cache_read": 0.11, "cache_write": 2.75},
    "haiku": {"input": 0.11, "output": 0.55, "cache_read": 0.011, "cache_write": 0.1375},
    "sol": {"input": 2.20, "output": 11.00, "cache_read": 0.11, "cache_write": 2.75},
    "astra": {"input": 8.80, "output": 44.00, "cache_read": 0.44, "cache_write": 11.00},
    "kimi": {"input": 4.40, "output": 22.00, "cache_read": 0.22, "cache_write": 5.50},
}


def _series(**tokens) -> dict[str, list[float]]:
    values = {query["Id"]: [] for query in spend.queries(ARNS)}
    for name, value in tokens.items():
        values[name] = value if isinstance(value, list) else [value]
    return values


@pytest.mark.parametrize(("key", "kind", "dollars"), [(key, kind, price) for key, prices in SHORT_PRICES.items() for kind, price in prices.items()])
def test_each_token_kind_of_each_model_is_priced(key, kind, dollars):
    assert spend.dollars(_series(**{f"{key}_{kind}": [400_000.0, 600_000.0]})) == pytest.approx(dollars)


@pytest.mark.parametrize(
    ("key", "limit", "short", "long"),
    [
        ("haiku", 100_000, 0.11 + 0.55 + 0.011 + 0.1375, 0.55 + 2.75 + 0.055 + 0.6875),
        ("sol", 272_000, 2.20 + 11.00 + 0.11 + 2.75, 4.40 + 16.50 + 0.22 + 5.50),
        ("astra", 272_000, 8.80 + 44.00 + 0.44 + 11.00, 17.60 + 66.00 + 0.88 + 22.00),
    ],
)
@pytest.mark.parametrize("over", [0, 1])
def test_a_request_above_a_models_limit_prices_its_day_long(key, limit, short, long, over):
    used = {f"{key}_{kind}": 1_000_000.0 for kind in ("input", "output", "cache_read", "cache_write")}
    # The size of a request is its input, cache reads and cache writes together.
    maxima = {f"{key}_input_max": [limit - 90_000.0 + over, 5.0], f"{key}_cache_read_max": 80_000.0, f"{key}_cache_write_max": 10_000.0}
    assert spend.dollars(_series(**used, **maxima)) == pytest.approx(long if over else short)


def test_a_haiku_request_that_is_nearly_all_cache_is_priced_long():
    used = {"haiku_input": 1000.0, "haiku_cache_read": 99_500.0, "haiku_output": 1000.0}
    maxima = {"haiku_input_max": 1000.0, "haiku_cache_read_max": 99_500.0}
    assert spend.dollars(_series(**used, **maxima)) == pytest.approx((1000 * 0.55 + 99_500 * 0.055 + 1000 * 2.75) / 1e6)


class _CloudWatch:
    """get_metric_data in pages, with 1000 input tokens for Sonnet."""

    def __init__(self, status="Complete", drop=None, empty=False):
        self.status, self.drop, self.empty, self.published, self.requests = status, drop, empty, [], []

    def get_metric_data(self, **request):
        self.requests.append(request)
        second = "NextToken" in request
        results = []
        for query in request["MetricDataQueries"]:
            if query["Id"] == self.drop:
                continue
            values = [500.0] if query["Id"] == "sonnet_input" and not self.empty else []
            status = self.status if second or query["Id"] != "sonnet_input" else "PartialData"
            results.append({"Id": query["Id"], "Values": values, "StatusCode": status})
        return {"MetricDataResults": results, **({} if second else {"NextToken": "more"})}

    def put_metric_data(self, **kwargs):
        self.published.append(kwargs)


NOON = 1_798_000_000  # 40 seconds after a whole minute


def _meter(cloudwatch, monkeypatch, event=None):
    monkeypatch.setenv("MODEL_IDS", json.dumps(ARNS))
    return meter.handler(event or {}, None, cloudwatch=cloudwatch, now=NOON)


def test_the_meter_publishes_the_last_day_of_whole_minutes(monkeypatch):
    cloudwatch = _CloudWatch()
    _meter(cloudwatch, monkeypatch)

    end = NOON - 40
    assert [(r["StartTime"].timestamp(), r["EndTime"].timestamp()) for r in cloudwatch.requests] == [(end - 86400, end)] * 2
    ((published,),) = [call["MetricData"] for call in cloudwatch.published]
    assert cloudwatch.published[0]["Namespace"] == "deerflow" and published["MetricName"] == "EstimatedDailyDollars"
    # Both pages count, and the point carries the end of its window.
    assert published["Value"] == pytest.approx(1000 * 2.20 / 1e6)
    assert published["Timestamp"].timestamp() == end


def test_the_meter_publishes_zero_for_a_day_without_use(monkeypatch):
    cloudwatch = _CloudWatch(empty=True)
    assert _meter(cloudwatch, monkeypatch) == {"dollars": 0.0}
    assert cloudwatch.published[0]["MetricData"][0]["Value"] == 0.0


@pytest.mark.parametrize("broken", [{"status": "InternalError"}, {"status": "PartialData"}, {"status": "Forbidden"}, {"drop": "kimi_output"}, {"drop": "astra_input_max"}])
def test_the_meter_publishes_nothing_when_a_series_is_not_complete(monkeypatch, broken):
    cloudwatch = _CloudWatch(**broken)
    with pytest.raises(spend.Incomplete):
        _meter(cloudwatch, monkeypatch)
    assert cloudwatch.published == []


def test_a_dry_run_of_the_meter_publishes_nothing(monkeypatch):
    cloudwatch = _CloudWatch()
    answer = _meter(cloudwatch, monkeypatch, {"dry_run": {"start": 60, "end": 120}})
    assert answer["totals"]["sonnet"]["input"] == 1000 and answer["dollars"] == pytest.approx(0.0022)
    assert cloudwatch.published == []


def test_the_alarm_trips_at_the_cap_and_when_the_meter_is_silent():
    definition = spend_alarm.alarm(30, "arn:fn")
    assert definition["ComparisonOperator"] == "GreaterThanOrEqualToThreshold" and definition["TreatMissingData"] == "breaching"
    assert definition["Threshold"] == 30 and definition["AlarmActions"] == ["arn:fn"]
    described = {**definition, "OKActions": [], "InsufficientDataActions": [], "StateValue": "OK"}
    assert spend_alarm.differences(described, 30.0, "arn:fn") == []
    assert spend_alarm.differences({**described, "Threshold": 0.000001}, 30, "arn:fn") == ["Threshold"]
    assert spend_alarm.differences({**described, "ActionsEnabled": False, "Dimensions": [{}]}, 30, "arn:fn") == ["ActionsEnabled", "Dimensions"]


def _at(second: float) -> str:
    return datetime.fromtimestamp(NOON + second, UTC).isoformat()


def _state_item(second: float, name: str, **reason) -> dict:
    """A history item; `reason` is the data only CloudWatch's own evaluation attaches."""
    new = {"stateValue": name, **({"stateReasonData": reason} if reason else {})}
    return {"Timestamp": _at(second), "HistorySummary": f"Alarm updated from X to {name}", "HistoryData": json.dumps({"newState": new})}


def _verdict(*, state="OK", threshold=30.0, history=(("INSUFFICIENT_DATA", 10), ("OK", 40)), points=((60, 4.0), (120, 4.0)), estimate=4.0, now=150, evaluated=None, judged=30.0):
    described = {**spend_alarm.alarm(threshold, "arn:fn"), "OKActions": [], "InsufficientDataActions": [], "StateValue": state}
    before = [{"Timestamp": _at(-100), "HistorySummary": "Alarm updated from OK to ALARM"}]
    items = before + [_state_item(second, name, **({} if evaluated == "never" else {"queryDate": _at(second if evaluated is None else evaluated), "threshold": judged})) for name, second in history]
    data = [{"Timestamp": _at(second), "Maximum": value} for second, value in points]
    return evidence.reset(described, before, items, data, estimate, 30.0, "arn:fn", NOON + now)[0]


@pytest.mark.parametrize(
    ("verdict", "facts"),
    [
        ("ready", {}),
        # Equality at the cap is over it.
        ("stop", {"points": ((60, 4.0), (120, 30.0))}),
        ("stop", {"estimate": 30.0}),
        # An old low point says nothing when a later one is high.
        ("stop", {"points": ((60, 4.0), (120, 31.0))}),
        ("stop", {"points": ((60, 31.0), (120, 4.0))}),
        # The meter went quiet after one low point.
        ("wait", {"points": ((60, 4.0),), "now": 181}),
        # A point from before the re-arm does not count.
        ("wait", {"points": ((5, 4.0),), "now": 60}),
        ("wait", {"points": ()}),
        ("wait", {"estimate": None}),
        ("wait", {"history": ()}),
        ("wait", {"history": (("INSUFFICIENT_DATA", 10),), "state": "INSUFFICIENT_DATA"}),
        ("wait", {"history": (("OK", 5), ("INSUFFICIENT_DATA", 10))}),
        # A late new trip.
        ("stop", {"state": "ALARM"}),
        ("stop", {"history": (("INSUFFICIENT_DATA", 10), ("OK", 40), ("ALARM", 50), ("OK", 55))}),
        ("stop", {"threshold": 0.000001}),
        # OK set by an operator, evaluated before the re-arm, or at another threshold.
        ("wait", {"evaluated": "never"}),
        ("wait", {"evaluated": 5}),
        ("wait", {"judged": 0.000001}),
    ],
)
def test_the_reset_verdict(verdict, facts):
    assert _verdict(**facts) == verdict


# The record a set-alarm-state call left in the live account, unchanged. Only
# its old state carries the data of an evaluation.
MANUAL_OK = {
    "Timestamp": "2026-12-30T22:23:30.416000-08:00",
    "HistorySummary": "Alarm updated from ALARM to OK",
    "HistoryData": json.dumps(
        {
            "version": "1.0",
            "oldState": {"stateValue": "ALARM", "stateReasonData": {"version": "1.0", "queryDate": "2026-12-31T06:22:42.507+0000", "threshold": 1e-06}},
            "newState": {"stateValue": "OK", "stateReason": "reset by owner"},
        }
    ),
}


def test_an_ok_set_by_an_operator_does_not_arm_the_alarm():
    described = {**spend_alarm.alarm(1e-06, "arn:fn"), "OKActions": [], "InsufficientDataActions": [], "StateValue": "OK"}
    rearm = {"Timestamp": "2026-12-30T22:23:25-08:00", "HistorySummary": "Alarm updated from ALARM to INSUFFICIENT_DATA"}
    assert evidence.armed(described, [], [MANUAL_OK, rearm], 1e-06, "arn:fn")[0] == "wait"


# ── Compose override ────────────────────────────────────────────────────────


def test_firewall_lets_through_the_gateway_address_of_the_override():
    override = yaml.safe_load((AWS / "compose.override.yaml").read_text(encoding="utf-8"))
    address = override["services"]["gateway"]["networks"]["deer-flow"]["ipv4_address"]
    firewall = (AWS / "host" / "metadata-firewall.sh").read_text(encoding="utf-8")
    assert f"GATEWAY_IP={address}\n" in firewall


@pytest.mark.skipif(shutil.which("docker") is None or subprocess.run(["docker", "compose", "version"], capture_output=True).returncode != 0, reason="docker compose is not installed")
def test_compose_renders_with_the_override(tmp_path):
    env_file = tmp_path / "empty.env"
    env_file.touch()
    env = {
        **os.environ,
        "DEER_FLOW_HOME": str(tmp_path),
        "DEER_FLOW_CONFIG_PATH": str(tmp_path / "c"),
        "DEER_FLOW_EXTENSIONS_CONFIG_PATH": str(tmp_path / "e"),
        "DEER_FLOW_REPO_ROOT": str(REPO_ROOT),
        "DEER_FLOW_COMPOSE_ENV_FILE": str(env_file),
        "BETTER_AUTH_SECRET": "x",
        "DEER_FLOW_INTERNAL_AUTH_TOKEN": "x",
    }
    command = ["docker", "compose", "--env-file", str(env_file), "-p", "deer-flow", "-f", str(REPO_ROOT / "docker" / "docker-compose.yaml"), "-f", str(AWS / "compose.override.yaml"), "config", "--format", "json"]
    result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stderr
    rendered = json.loads(result.stdout)

    assert rendered["services"]["gateway"]["networks"]["deer-flow"]["ipv4_address"] == "172.30.0.200"
    assert rendered["networks"]["deer-flow"]["ipam"]["config"] == [{"subnet": "172.30.0.0/24", "ip_range": "172.30.0.0/25"}]
    # The other services stay on the network, and only nginx is published.
    assert all("deer-flow" in service["networks"] for service in rendered["services"].values())
    published = {name: [port.get("host_ip") for port in service.get("ports", [])] for name, service in rendered["services"].items() if service.get("ports")}
    assert published == {"nginx": ["127.0.0.1"]}


# ── Operator scripts ────────────────────────────────────────────────────────


@posix
@pytest.mark.parametrize("exit_code", [0, 3])
def test_remote_command_reports_the_exit_code_of_the_script(tmp_path, exit_code):
    _stub(tmp_path, "sudo", 'exec "$@"')
    env = {**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}"}
    # `cat` stands for a command that reads stdin and must not eat the script.
    script = f"cat\necho 'quotes \"and\" $((1+1))'\ncat <<'END'\nheredoc\nEND\nexit {exit_code}"
    built = subprocess.run(["bash", "-c", '. "$1"; remote_command "$2"', "_", str(AWS / "lib.sh"), script], env=env, capture_output=True, text=True, check=True)
    (command,) = json.loads(built.stdout)["command"]

    result = subprocess.run(command, shell=True, env=env, capture_output=True, text=True, timeout=60)

    assert result.stdout.splitlines() == ['quotes "and" $((1+1))', "heredoc", f"DEERFLOW_RC={exit_code}"]


# A stateful stand-in for the AWS CLI calls that the operator scripts make.
FAKE_AWS = """
import base64, hashlib, json, os, re, select, subprocess, sys, time
from datetime import UTC, datetime
from pathlib import Path

import jmespath

path = Path(os.environ["FAKE_STATE"])
state = json.loads(path.read_text()) if path.exists() else {"stacks": [], "volumes": {}, "log": []}
APP = "arn:aws:bedrock:us-east-1:111122223333:application-inference-profile"
SCRIPTS = path.parent / "scripts"
MODELS = json.loads((SCRIPTS / "models.json").read_text())["models"]
for key, value in (("snapshots", {}), ("owner", "deerflow"), ("denies", []), ("policy", None), ("update_failed", False), ("alarm", "OK"), ("threshold", 10.0), ("boot", 1),
                   ("alarm_def", None), ("history", []), ("params", {"daily-cap": "10", "sonnet-profile-arn": "x", "haiku-profile-arn": "x"}), ("usage", {}), ("calls", 0),
                   ("lambdas", {"deerflow-breaker": {}}), ("roles", ["deerflow-instance", "deerflow-breaker", "AWSDataLifecycleManagerDefaultRole"]), ("instance_policy", "two models"),
                   ("profiles", {m["profile_name"]: f"{APP}/{m['key']}" for m in MODELS}),
                   ("budget", {"BudgetName": "deerflow", "BudgetLimit": {"Amount": "418", "Unit": "USD"}, "CostFilters": {"TagKeyValue": ["user:app$deerflow"]}, "CalculatedSpend": {}, "LastUpdatedTime": 1})):
    state.setdefault(key, value)
args = sys.argv[1:]
op = " ".join(args[:2])


def option(name):
    return args[args.index(name) + 1] if name in args else ""


def done(code=0):
    path.write_text(json.dumps(state))
    if out:
        print(out)
    sys.exit(code)


def document(value):
    return json.loads(Path(value.removeprefix("file://")).read_text()) if value.startswith("file://") else json.loads(value)


def stamp(offset=0):
    return datetime.fromtimestamp(time.time() + offset, UTC).isoformat()


def transition(to, **reason):
    data = {"newState": {"stateValue": to, **reason}}
    state["history"].insert(0, {"Timestamp": stamp(), "HistorySummary": f"Alarm updated from {state['alarm']} to {to}", "HistoryData": json.dumps(data)})
    state["alarm"] = to


def metric_data(queries):
    # Token sums of the paid calls, plus ESTIMATE dollars of Sonnet input.
    results = []
    for wanted in queries:
        metric = wanted["MetricStat"]["Metric"]
        key = metric["Dimensions"][0]["Value"]
        used = state["usage"].get(key, {})
        value = used.get(metric["MetricName"], 0)
        if wanted["Id"] == "sonnet_input":
            value += float(os.environ.get("ESTIMATE", "0.5")) / 2.2 * 1e6 + float(os.environ.get("OTHER_TRAFFIC", "0"))
        if wanted["MetricStat"]["Stat"] == "Maximum":
            value = min(value, 3000)
        results.append({"Id": wanted["Id"], "Values": [value] if value else [], "StatusCode": os.environ.get("METRIC_STATUS", "Complete")})
    return {"MetricDataResults": results, "Messages": []}


def price():
    sys.path.insert(0, str(SCRIPTS / "breaker"))
    import spend

    wanted = spend.queries({model["key"]: model["key"] for model in MODELS})
    return spend.dollars({item["Id"]: item["Values"] for item in metric_data(wanted)["MetricDataResults"]})


out, query = "", option("--query")
if op == os.environ.get("FAIL_OP"):
    print("An error occurred (Throttling): try later", file=sys.stderr)
    done(255)
if op == "sts get-caller-identity":
    out = os.environ.get("FAKE_ACCOUNT", "111122223333")
elif op == "cloudformation describe-stacks":
    if option("--stack-name") not in state["stacks"]:
        print(f"An error occurred (ValidationError): Stack with id {option('--stack-name')} does not exist", file=sys.stderr)
        done(255)
    if "StackStatus" in query:
        out = "CREATE_COMPLETE\\t" + state["owner"]
    else:
        out = "i-1" if "InstanceId" in query else "ami-1"
elif op == "cloudformation create-stack":
    state["log"].append(args[1])
    state["stacks"].append(option("--stack-name"))
elif op == "cloudformation create-change-set":
    state["change"] = args
elif op == "cloudformation delete-change-set":
    pass
elif op == "cloudformation describe-change-set":
    if "Changes" in query:
        # The real query runs against the shape DescribeChangeSet returns.
        def detail(name, recreation, evaluation="Static"):
            return {"Evaluation": evaluation, "Target": {"Attribute": "Properties", "Name": name, "RequiresRecreation": recreation}}

        resize = [detail("InstanceType", "Conditionally"), detail("InstanceType", "Conditionally", "Dynamic")]
        scenarios = {
            "": None,
            "resize": ("Modify", "Conditional", resize),
            "replaced": ("Modify", "True", resize),
            "new image": ("Modify", "True", [*resize, detail("ImageId", "Always")]),
            "image not yet known": ("Modify", "Conditional", [*resize, detail("ImageId", "Always", "Dynamic")]),
            "user data too": ("Modify", "Conditional", [*resize, detail("UserData", "Conditionally")]),
            "no details": ("Modify", "Conditional", []),
            "removed": ("Remove", None, []),
        }
        kind = os.environ.get("CHANGE", "")
        if not kind and any("ParameterValue=t4g" in arg for arg in state["change"]):
            kind = "resize"
        changes = []
        if scenarios[kind]:
            action, replacement, details = scenarios[kind]
            resource = {"Action": action, "ResourceType": "AWS::EC2::Instance", "LogicalResourceId": "Instance", "Details": details}
            if replacement:
                resource["Replacement"] = replacement
            changes.append({"ResourceChange": resource})
        out = "\t".join(jmespath.search(query, {"Changes": changes}))
    elif os.environ.get("NO_CHANGES"):
        out = "FAILED\\tThe submitted information didn't contain changes."
    else:
        out = "CREATE_COMPLETE\\tNone"
elif op == "cloudformation set-stack-policy":
    state["policy"] = json.loads(option("--stack-policy-body"))
elif op == "cloudformation execute-change-set":
    state["log"].append("update-stack")
    # A Conditional change that CloudFormation turns into a replacement.
    if os.environ.get("REPLACES_AT_EXECUTE"):
        kept = any(
            s["Effect"] == "Deny" and "Update:Replace" in s["Action"] and s["Resource"] == "LogicalResourceId/Instance"
            for s in (state["policy"] or {}).get("Statement", [])
        )
        state["update_failed"] = kept
        if not kept:
            state["log"].append("replaced-instance")
elif op == "cloudformation wait" and args[2] == "stack-update-complete" and state["update_failed"]:
    done(255)
elif op == "cloudformation delete-stack":
    state["log"].append(f"delete-stack {option('--stack-name')}")
    state["stacks"].remove(option("--stack-name"))
    for value in state["volumes"].values():
        if value["tag"] == option("--stack-name"):
            value["instance"] = None
elif op == "ec2 modify-instance-attribute":
    pass
elif op == "ec2 describe-instances" and "RootDeviceType" in query:
    out = "\t".join([state.get("power", "running"), "ebs", "arm64", state.get("type", "c7g.2xlarge")])
elif op == "ec2 describe-instance-types":
    out = "x86_64" if option("--instance-types").startswith("c7i") else "arm64"
elif op == "ec2 describe-instances" and "State.Name" in query:
    out = state.get("power", "running")
elif op == "ec2 describe-instances" and "PublicIpAddress" in query:
    out = os.environ.get("PUBLIC_IP", "None")
elif op == "ec2 describe-security-groups":
    out = os.environ.get("INBOUND_RULES", "0")
elif op in ("ec2 stop-instances", "ec2 start-instances", "ec2 reboot-instances"):
    if op != "ec2 reboot-instances":
        state["power"] = "stopped" if "stop" in args[1] else "running"
    elif not os.environ.get("NO_REBOOT"):
        state["boot"] += 1
    if op == "ec2 reboot-instances":
        state["log"].append("reboot")
    state["log"].append(args[1])
elif op == "ec2 delete-volume":
    state["log"].append(f"delete-volume {option('--volume-id')}")
    del state["volumes"][option("--volume-id")]
elif op == "ssm describe-instance-information":
    out = "Online"
elif op == "ec2 describe-volumes":
    if "--volume-ids" in args:
        volume = state["volumes"][option("--volume-ids")]
        tag = re.search(r"Key=='([\\w-]+)'", query)
        out = (volume.get(tag[1].removeprefix("deerflow-")) if tag else volume["instance"]) or "None"
    else:
        tag = option("--filters").rsplit("Values=", 1)[1]
        out = "\\t".join(key for key, value in state["volumes"].items() if value["tag"] == tag)
elif op == "ec2 create-volume":
    out = f"vol-{len(state['volumes']) + 1}"
    specification = option("--tag-specifications")
    volume = {"tag": re.search(r"deerflow-data,Value=([\\w-]+)", specification)[1], "instance": None}
    for name in ("source", "blank"):
        if match := re.search(rf"deerflow-{name},Value=([\\w-]+)", specification):
            volume[name] = match[1]
    state["volumes"][out] = volume
    state["log"].append(f"create-volume {out} {option('--snapshot-id') or 'empty'}")
elif op in ("ec2 attach-volume", "ec2 detach-volume"):
    volume = option("--volume-id")
    state["volumes"][volume]["instance"] = option("--instance-id") or None
    state["log"].append(f"{args[1]} {volume}")
elif op == "ec2 create-tags":
    key, value = re.match(r"Key=([\\w-]+),Value=([\\w-]+)", option("--tags")).groups()
    state["volumes"][option("--resources")]["tag" if key == "deerflow-data" else key.removeprefix("deerflow-")] = value
elif op == "ec2 create-snapshot":
    out = f"snap-{len(state['snapshots']) + 1}"
    state["snapshots"][out] = option("--volume-id")
    state["log"].append("snapshot")
elif op == "ec2 describe-snapshots":
    if "VolumeId" in query:
        out = os.environ.get("SNAPSHOT_OF", state["snapshots"].get(option("--snapshot-ids"), "vol-none")) + "\\tcompleted"
    else:
        out = "completed"
elif op == "ssm get-parameter" and option("--name").removeprefix("/deerflow/") in state["params"]:
    out = state["params"][option("--name").removeprefix("/deerflow/")]
elif op == "ssm get-parameters":
    out = state["params"].get(option("--names").removeprefix("/deerflow/"), "None")
elif op == "ssm put-parameter":
    name = option("--name").removeprefix("/deerflow/")
    state["params"][name] = option("--value")
    state["log"].append(f"put {name}")
elif op == "bedrock list-inference-profiles":
    out = json.dumps([[name, arn] for name, arn in state["profiles"].items()])
elif op == "bedrock create-inference-profile":
    name = option("--inference-profile-name")
    (made,) = [m for m in MODELS if m["profile_name"] == name]
    out = state["profiles"][name] = f"{APP}/{made['key']}"
    state["log"].append(f"create-profile {name}")
elif op == "bedrock get-inference-profile":
    key = option("--inference-profile-identifier").rsplit("/", 1)[1]
    (model,) = [m for m in MODELS if key in (m["key"], m["profile_name"])]
    base = os.environ.get("PROFILE_SOURCE", model["source"].removeprefix("us."))
    out = json.dumps([f"arn:aws:bedrock:{region}::foundation-model/{base}" for region in ("us-east-1", "us-west-2")])
elif op == "bedrock-runtime converse":
    request = json.loads(option("--cli-input-json"))
    prefix = request["messages"][0]["content"][0]["text"]
    cached = prefix in state.setdefault("cached", [])
    state["cached"].append(prefix)
    usage = {"inputTokens": 20, "outputTokens": 5, "cacheReadInputTokens": 1800 if cached else 0, "cacheWriteInputTokens": 0 if cached else 1800}
    if os.environ.get("NO_CACHE"):
        usage["cacheReadInputTokens"] = 0
    totals = state["usage"].setdefault(request["modelId"].rsplit("/", 1)[1], {})
    for name, count in usage.items():
        metric = name[0].upper() + name[1:-1] + "Count"
        totals[metric] = totals.get(metric, 0) + count
    state["calls"] += 1
    state.setdefault("requests", []).append(request)
    state["log"].append("paid-call")
    out = json.dumps({"usage": usage})
elif op == "lambda get-function" or op == "lambda get-function-configuration":
    name = option("--function-name")
    if name not in state["lambdas"]:
        done(255)
    out = state["lambdas"][name].get("sha", "none") if "CodeSha256" in query else f"arn:{name.removeprefix('deerflow-')}"
elif op in ("lambda create-function", "lambda update-function-code"):
    name = option("--function-name")
    function = state["lambdas"].setdefault(name, {})
    function["sha"] = hashlib.sha256(Path(option("--zip-file").removeprefix("fileb://")).read_bytes()).hexdigest()
    if option("--environment").startswith("file://"):
        function["env"] = document(option("--environment"))["Variables"]
elif op == "lambda update-function-configuration":
    state["lambdas"][option("--function-name")]["env"] = document(option("--environment"))["Variables"]
elif op == "lambda get-policy":
    out = state["lambdas"].get(option("--function-name"), {}).get("permission", "")
elif op == "lambda add-permission":
    state["lambdas"][option("--function-name")]["permission"] = option("--statement-id")
elif op == "lambda invoke":
    os.environ.update(state["lambdas"]["deerflow-meter"]["env"])
    sys.path[:0] = [str(SCRIPTS / "breaker")]
    import meter

    class CloudWatch:
        def get_metric_data(self, **request):
            answer = metric_data(request["MetricDataQueries"])
            # The window of the batch holds only the batch.
            for item in answer["MetricDataResults"]:
                if item["Id"] == "sonnet_input":
                    item["Values"] = [item["Values"][0] - float(os.environ.get("ESTIMATE", "0.5")) / 2.2 * 1e6]
            return answer

    result = meter.handler(json.loads(option("--payload")), None, cloudwatch=CloudWatch())
    Path(args[-1]).write_text(json.dumps(result))
    out = "{}"
elif op == "iam get-role":
    if option("--role-name") not in state["roles"]:
        done(255)
    out = "arn:role"
elif op == "dlm create-default-role":
    state["roles"].append("AWSDataLifecycleManagerDefaultRole")
elif op == "iam create-role":
    state["roles"].append(option("--role-name"))
elif op in ("iam create-policy", "iam create-policy-version"):
    state["instance_policy"] = Path(option("--policy-document").removeprefix("file://")).read_text()
    state["log"].append("instance-policy")
elif op in ("iam get-policy", "iam get-instance-profile"):
    out = "1"
elif op == "iam put-role-policy":
    state.setdefault("role_policies", {})[option("--role-name")] = json.loads(option("--policy-document"))
elif op in ("iam list-policy-versions", "iam put-role-permissions-boundary", "iam attach-role-policy",
            "iam create-instance-profile", "iam add-role-to-instance-profile"):
    pass
elif op in ("events put-rule", "events put-targets"):
    out = "0" if "targets" in args[1] else "arn:rule"
    state["log"].append(args[1])
elif op == "dlm get-lifecycle-policies":
    out = "policy-1"
elif op == "budgets describe-budget":
    out = state["budget"]["BudgetLimit"]["Amount"] if "Amount" in query else json.dumps(state["budget"])
elif op == "budgets update-budget":
    state["budget"] = document(option("--new-budget"))
    state["log"].append("update-budget")
elif op == "iam list-role-policies":
    out = "\t".join(jmespath.search(query, {"PolicyNames": state["denies"]}))
elif op == "iam delete-role-policy":
    state["denies"].remove(option("--policy-name"))
    state["log"].append(f"delete {option('--policy-name')}")
    if os.environ.get("TRIPS_DURING_DELETE"):
        state["denies"].append("deerflow-breaker-deny-22222222-2222-4222-8222-222222222222")
        state["alarm"] = "ALARM"
    if os.environ.get("INTERRUPTED_AT_DELETE"):
        done(130)
elif op == "cloudwatch put-metric-alarm":
    state["alarm_def"] = json.loads(option("--cli-input-json"))
    state["threshold"] = state["alarm_def"]["Threshold"]
    state["log"].append(f"put-alarm {state['threshold']:g}")
    # Any spend is over a threshold this small, so the breaker runs.
    if state["threshold"] < 1:
        state["denies"], state["alarm"] = ["deerflow-breaker-deny-33333333-3333-4333-8333-333333333333"], "ALARM"
elif op == "cloudwatch set-alarm-state":
    transition(option("--state-value"))
    state["log"].append("set-alarm-state")
    # CloudWatch evaluates the points again, unless someone sets the state first.
    if os.environ.get("SET_OK_BY_HAND"):
        transition("OK", stateReason="reset by owner")
    else:
        transition(os.environ.get("ALARM_AFTER_RESET", "OK"), stateReasonData={"queryDate": stamp(), "threshold": state["threshold"]})
elif op == "cloudwatch describe-alarms" and "Threshold" in query:
    out = str(state["threshold"])
elif op == "cloudwatch describe-alarms":
    definition = state["alarm_def"] or {"AlarmName": "deerflow-daily-spend", "Metrics": [], "Threshold": state["threshold"]}
    out = json.dumps([{**definition, "OKActions": [], "InsufficientDataActions": [], "StateValue": state["alarm"]}])
elif op == "cloudwatch get-metric-data":
    out = json.dumps(metric_data(document(option("--metric-data-queries"))))
elif op == "cloudwatch get-metric-statistics":
    value = os.environ.get("POINT")
    age = float(os.environ.get("POINT_AGE", "0"))
    out = json.dumps([] if value == "none" else [{"Timestamp": stamp(-age), "Maximum": float(value) if value else price()}])
elif op == "cloudwatch describe-alarm-history" and option("--history-item-type") == "StateUpdate":
    out = json.dumps(jmespath.search(query, {"AlarmHistoryItems": state["history"]}))
elif op == "cloudwatch describe-alarm-history":
    out = "Successfully executed action arn:aws:lambda"
elif op == "logs filter-log-events":
    out = "put deerflow-breaker-deny"
elif op == "ssm start-session":
    # session-manager-plugin ends the session when its stdin reaches EOF.
    if select.select([0], [], [], 0)[0] and not os.read(0, 1):
        print("Cannot perform start session: EOF", file=sys.stderr)
        sys.exit(255)
    encoded = re.search(r"echo (\\S+) \\| base64", option("--parameters"))[1]
    script = base64.b64decode(encoded).decode()
    names = ("boot_id", "checks.sh resume", "is-active deerflow-cloudflared", "restore_marker.py", "check_ingress.py", "echo installed", "quiesce.sh", "setup.sh", "umount", "VALUE")
    step = next((name for name in names if name in script), script)
    if step == "boot_id":
        out = f"BOOT {state['boot']}\\n"
    else:
        state["log"].append(f"host {step}")
    if step == "restore_marker.py":
        out = "SHA " + "b" * 64 + "\\nADMIN " + os.environ.get("ADMINS", "admin@example.test") + "\\n"
    if step == "echo installed":
        out = "installed\\n"
    if step == "VALUE":
        out = "VALUE hostname app.example.test\\nVALUE access-team team\\nVALUE access-aud aud123\\n"
    if step.endswith("checks.sh models"):
        denies = state["denies"] and not os.environ.get("DENY_IGNORED")
        state["probes"] = state.get("probes", 0) + 1
        reported = MODELS
        broken = state["probes"] >= int(os.environ.get("BROKEN_FROM", "99"))
        if broken and os.environ["BROKEN"] == "repeats one model":
            reported = MODELS[:1] * len(MODELS)
        out = "".join(f"MODEL {m['name']} {'denied' if denies else 'answers'}\\n" for m in reported)
    failed = step == os.environ.get("FAIL_STEP")
    if step.endswith("checks.sh models") and state["probes"] >= int(os.environ.get("BROKEN_FROM", "99")):
        failed = os.environ["BROKEN"] == "command fails"
    if os.environ.get("HOST_ROOT"):
        # The script really runs, with the shell options the host uses: none.
        script = script.replace("/opt/deer-flow", os.environ["HOST_ROOT"])
        failed = subprocess.run(["bash", "-c", script], capture_output=True).returncode != 0
    out += "DEERFLOW_RC=" + ("1" if failed else "0")
elif op.split()[1] in ("describe-vpcs", "describe-subnets", "describe-instances", "get-parameter"):
    out = "x"
elif args[1] != "wait":
    sys.exit(f"unexpected call: {args}")
done()
"""


@pytest.fixture
def deploy(tmp_path):
    scripts = tmp_path / "scripts"
    shutil.copytree(AWS, scripts, ignore=shutil.ignore_patterns("site.env", "__pycache__"))
    (tmp_path / "fake_aws.py").write_text(FAKE_AWS, encoding="utf-8")
    _stub(tmp_path, "aws", f'exec "{sys.executable}" "{tmp_path / "fake_aws.py"}" "$@"')
    _stub(tmp_path, "session-manager-plugin", "true")
    _stub(tmp_path, "sleep", "true")
    _stub(tmp_path, "curl", 'printf "HTTP/2 %s\\r\\nlocation: %s\\r\\n\\r\\n" "${CURL_STATUS:-302}" "$CURL_LOCATION"')
    state = tmp_path / "state.json"
    env = {
        **os.environ,
        "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
        "FAKE_STATE": str(state),
        "REPO_URL": "https://example.test/repo.git",
        "REF": "a" * 40,
        "ALLOWED_EMAIL_DOMAIN": "corp.example",
        "STACK": "deerflow",
        "EXPECTED_ACCOUNT_ID": "111122223333",
        "WAIT_TRIES": "3",
    }

    def run(*arguments, script="deploy.sh", **extra):
        result = subprocess.run(["bash", str(scripts / script), *arguments], env={**env, "HOME": str(tmp_path), **extra}, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
        saved = json.loads(state.read_text()) if state.exists() else {"log": [], "volumes": {}}
        log, saved["log"] = saved["log"], []
        state.write_text(json.dumps(saved))
        return result, log, saved["volumes"]

    def change(**values):
        saved = json.loads(state.read_text()) if state.exists() else {"stacks": [], "volumes": {}, "log": []}
        state.write_text(json.dumps({**saved, **values}))

    run.change = change
    run.read = lambda: json.loads(state.read_text())
    return run


@posix
def test_deploy_creates_once_and_closes_the_site_before_an_update(deploy):
    result, log, volumes = deploy()
    assert result.returncode == 0, result.stderr
    assert log == ["create-stack", "create-volume vol-1 empty", "attach-volume vol-1", "host setup.sh"]
    assert volumes["vol-1"]["blank"] == "0"

    result, log, volumes = deploy()
    assert result.returncode == 0, result.stderr
    # The site is closed and the data saved before the stack changes.
    assert log == ["host echo installed", "host quiesce.sh", "snapshot", "update-stack", "host setup.sh"]
    assert list(volumes) == ["vol-1"]


@posix
def test_deploy_gives_the_host_the_email_domain(deploy, tmp_path):
    host = tmp_path / "checkout"
    (host / "deploy" / "aws" / "host").mkdir(parents=True)
    (host / "deploy" / "aws" / "host" / "setup.sh").write_text(f'printf %s "$ALLOWED_EMAIL_DOMAIN" >"{host}/domain"\n', encoding="utf-8")
    _stub(tmp_path, "git", "true")
    result, _, _ = deploy(HOST_ROOT=str(host))
    assert result.returncode == 0, result.stderr
    assert (host / "domain").read_text(encoding="utf-8") == "corp.example"


@posix
@pytest.mark.parametrize("command", [("deploy.sh",), ("deploy.sh", "rollback", "snap-9"), ("restore.sh", "snap-1")])
@pytest.mark.parametrize("domain", ["", "corp", "a@corp.example", TOO_LONG_DOMAIN])
def test_a_bad_email_domain_stops_the_deploy_before_it_changes_anything(deploy, command, domain):
    deploy()
    deploy(script="backup.sh")
    script, *arguments = command
    result, log, volumes = deploy(*arguments, script=script, ALLOWED_EMAIL_DOMAIN=domain)
    assert result.returncode != 0
    assert "ALLOWED_EMAIL_DOMAIN" in result.stderr
    assert log == []
    assert list(volumes) == ["vol-1"]


@posix
def test_deploy_leaves_the_data_alone_when_the_stack_cannot_be_stopped(deploy):
    deploy()
    result, log, _ = deploy(FAIL_STEP="quiesce.sh")
    assert result.returncode != 0
    assert log[-1] == "host quiesce.sh"


@posix
def test_rollback_keeps_the_replaced_volume(deploy):
    deploy()
    result, log, volumes = deploy("rollback", "snap-9")
    assert result.returncode == 0, result.stderr
    assert log[log.index("host umount") :] == ["host umount", "detach-volume vol-1", "create-volume vol-2 snap-9", "attach-volume vol-2", "host setup.sh"]
    assert volumes["vol-1"] == {"tag": "replaced-deerflow", "instance": None, "blank": "0"}
    assert volumes["vol-2"] == {"tag": "deerflow", "instance": "i-1", "source": "snap-9"}


@posix
def test_backup_restore_and_teardown_delete_only_what_they_made(deploy):
    deploy()
    result, log, _ = deploy(script="backup.sh")
    assert result.returncode == 0, result.stderr
    assert log == ["host restore_marker.py", "snapshot"]

    result, log, volumes = deploy("snap-1", script="restore.sh")
    assert result.returncode == 0, result.stdout + result.stderr
    assert log[-2:] == ["delete-stack deerflow-restore", "delete-volume vol-2"]
    assert list(volumes) == ["vol-1"]

    result, log, volumes = deploy(script="teardown.sh")
    assert result.returncode != 0 and log == [] and list(volumes) == ["vol-1"]

    result, log, volumes = deploy(script="teardown.sh", CONFIRM="deerflow")
    assert result.returncode == 0, result.stderr
    assert log == ["host quiesce.sh", "snapshot", "delete-stack deerflow", "delete-volume vol-1"]


@posix
def test_host_checks_run_while_the_site_is_closed(deploy):
    deploy()
    result, log, _ = deploy("host", script="accept.sh")
    assert result.returncode == 0, result.stderr
    checks = "host bash /opt/deer-flow/deploy/aws/host/checks.sh"
    assert log == [f"{checks} chat", f"{checks} sandbox", f"{checks} guard", f"{checks} register"]

    result, log, _ = deploy("host", script="accept.sh", FAIL_STEP=f"{checks[5:]} sandbox")
    assert result.returncode != 0
    assert log[-1] == f"{checks} sandbox"


@posix
@pytest.mark.parametrize("script", ["teardown.sh", "deploy.sh"])
def test_a_failed_snapshot_stops_before_anything_changes(deploy, script):
    deploy()
    result, log, volumes = deploy(script=script, CONFIRM="deerflow", FAIL_OP="ec2 create-snapshot")
    assert result.returncode != 0
    assert log[-1] == "host quiesce.sh"
    assert list(volumes) == ["vol-1"]


@posix
def test_a_failed_volume_lookup_creates_no_second_volume(deploy, tmp_path):
    deploy()
    # The scripts call the helper inside $(...), where `set -e` does not apply.
    probe = 'set -euo pipefail\n. "$(dirname "$0")/lib.sh"\nvolume=$(ensure_data_volume deerflow i-1)\n'
    (tmp_path / "scripts" / "probe.sh").write_text(probe, encoding="utf-8")
    result, log, volumes = deploy(script="probe.sh", FAIL_OP="ec2 describe-volumes")
    assert result.returncode != 0
    assert log == []
    assert list(volumes) == ["vol-1"]


@posix
def test_pause_drains_before_stopping_and_resume_checks_the_host(deploy):
    deploy()
    result, log, _ = deploy(script="pause.sh", FAIL_STEP="quiesce.sh")
    assert result.returncode != 0
    assert log == ["host quiesce.sh"]

    result, log, _ = deploy(script="pause.sh")
    assert result.returncode == 0, result.stderr
    assert log == ["host quiesce.sh", "stop-instances"]
    result, log, _ = deploy(script="pause.sh")
    assert result.returncode == 0 and log == []

    result, log, _ = deploy("resume", script="pause.sh")
    assert result.returncode == 0, result.stderr
    assert log == ["start-instances", "host checks.sh resume"]


@posix
@pytest.mark.parametrize(
    ("firewall", "enabled", "succeeds", "starts"),
    [(True, True, True, True), (False, True, False, False), (True, False, True, False)],
)
def test_resume_opens_the_site_only_with_the_firewall_and_an_enabled_connector(tmp_path, firewall, enabled, succeeds, starts):
    calls = tmp_path / "calls"
    _stub(tmp_path, "systemctl", f'''echo "$*" >>"{calls}"; [ "$1" != is-enabled ] || exit {0 if enabled else 1}''')
    _stub(tmp_path, "iptables", f"exit {0 if firewall else 1}")
    env = {**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}"}

    result = subprocess.run(["bash", str(AWS / "host" / "checks.sh"), "resume"], env=env, capture_output=True, text=True, timeout=60)

    assert (result.returncode == 0) is succeeds, result.stdout + result.stderr
    assert ("start deerflow-cloudflared" in calls.read_text().splitlines()) is starts


@posix
@pytest.mark.parametrize(("pause", "expected"), [("1", "stop deerflow-cloudflared"), ("0", "disable --now deerflow-cloudflared")])
def test_a_pause_leaves_the_connector_enabled_for_the_next_boot(tmp_path, pause, expected):
    calls = tmp_path / "calls"
    _stub(tmp_path, "systemctl", f'echo "$*" >>"{calls}"')
    env = {**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}", "PAUSE": pause}

    subprocess.run(["bash", str(AWS / "host" / "quiesce.sh")], env=env, capture_output=True, text=True, timeout=60, check=True)

    assert calls.read_text().splitlines()[-1] == expected


@posix
def test_teardown_without_a_stack_still_snapshots_the_volume(deploy):
    deploy()
    deploy.change(stacks=[], volumes={"vol-1": {"tag": "deerflow", "instance": None}})
    result, log, volumes = deploy(script="teardown.sh", CONFIRM="deerflow")
    assert result.returncode == 0, result.stderr
    assert log == ["snapshot", "delete-volume vol-1"]


@posix
@pytest.mark.parametrize("broken", [{"FAIL_OP": "cloudformation describe-stacks"}, {"FAIL_OP": "ec2 describe-volumes"}, {"SNAPSHOT_OF": "vol-7"}])
def test_teardown_keeps_the_volume_unless_every_lookup_and_the_snapshot_hold(deploy, broken):
    deploy()
    result, log, volumes = deploy(script="teardown.sh", CONFIRM="deerflow", **broken)
    assert result.returncode != 0
    assert not [entry for entry in log if entry.startswith("delete-volume")]
    assert list(volumes) == ["vol-1"]


@posix
def test_teardown_removes_a_host_that_never_got_the_code(deploy, tmp_path):
    deploy()
    result, log, volumes = deploy(script="teardown.sh", CONFIRM="deerflow", HOST_ROOT=str(tmp_path / "no-checkout"))
    assert result.returncode == 0, result.stderr
    assert "delete-volume vol-1" in log and volumes == {}


@posix
def test_teardown_stops_when_the_host_refuses_to_close(deploy, tmp_path):
    deploy()
    # quiesce.sh exits 1 while a run is active.
    checkout = tmp_path / "checkout"
    (checkout / "deploy" / "aws" / "host").mkdir(parents=True)
    (checkout / "deploy" / "aws" / "host" / "quiesce.sh").write_text("exit 1\n", encoding="utf-8")
    result, log, volumes = deploy(script="teardown.sh", CONFIRM="deerflow", HOST_ROOT=str(checkout))
    assert result.returncode != 0
    assert log == ["host quiesce.sh"]
    assert list(volumes) == ["vol-1"]


@posix
def test_restore_refuses_a_clone_it_did_not_create(deploy, tmp_path):
    deploy()
    deploy(script="backup.sh")
    deploy("snap-1", script="restore.sh", KEEP="1")
    result, log, volumes = deploy("snap-1", script="restore.sh", FAIL_STEP="setup.sh")
    assert result.returncode != 0
    assert log == []
    assert sorted(volumes) == ["vol-1", "vol-2"]


@posix
def test_a_failed_restore_removes_only_what_it_created(deploy):
    deploy()
    deploy(script="backup.sh")
    result, log, volumes = deploy("snap-1", script="restore.sh", FAIL_STEP="setup.sh")
    assert result.returncode != 0
    assert log[-2:] == ["delete-stack deerflow-restore", "delete-volume vol-2"]
    assert list(volumes) == ["vol-1"]


@posix
def test_a_retried_rollback_reuses_the_restored_volume(deploy):
    deploy()
    deploy("rollback", "snap-9", FAIL_STEP="setup.sh")
    result, log, volumes = deploy("rollback", "snap-9")
    assert result.returncode == 0, result.stderr
    assert not [entry for entry in log if entry.startswith(("create-volume", "detach-volume"))]
    assert sorted(volumes) == ["vol-1", "vol-2"]


@posix
@pytest.mark.parametrize("ref", ["main", "a" * 39])
def test_a_malformed_ref_changes_nothing(deploy, ref):
    deploy()
    result, log, _ = deploy(REF=ref)
    assert result.returncode != 0
    assert log == []


@posix
def test_an_update_that_would_replace_the_instance_is_refused_before_anything_stops(deploy):
    deploy()
    result, log, _ = deploy(CHANGE="replaced")
    assert result.returncode != 0
    assert "replace" in result.stderr
    assert log == []


@posix
@pytest.mark.parametrize("command", [(), ("resize", "t4g.xlarge")])
def test_an_update_runs_only_under_a_policy_that_keeps_the_instance(deploy, command):
    deploy()
    result, log, _ = deploy(*command, FAIL_OP="cloudformation set-stack-policy")
    assert result.returncode != 0
    assert log == []

    # CloudFormation decides at execution that the Conditional change replaces.
    result, log, _ = deploy(*command, REPLACES_AT_EXECUTE="1")
    assert result.returncode != 0
    assert "update-stack" in log and "replaced-instance" not in log


@posix
def test_a_resize_closes_snapshots_changes_only_the_type_and_reopens(deploy):
    deploy()
    result, log, volumes = deploy("resize", "t4g.xlarge")
    assert result.returncode == 0, result.stdout + result.stderr
    assert log == ["host quiesce.sh", "snapshot", "update-stack", "host checks.sh resume"]
    assert list(volumes) == ["vol-1"]
    change = deploy.read()["change"]
    assert "--use-previous-template" in change
    assert "ParameterKey=AmiId,UsePreviousValue=true" in change
    assert "ParameterKey=InstanceType,ParameterValue=t4g.xlarge" in change


@posix
@pytest.mark.parametrize("change", ["replaced", "new image", "image not yet known", "user data too", "no details", "removed"])
def test_a_resize_that_is_more_than_a_resize_is_refused(deploy, change):
    deploy()
    result, log, _ = deploy("resize", "t4g.xlarge", CHANGE=change)
    assert result.returncode != 0
    assert "replace" in result.stderr
    assert log == []


@posix
def test_a_resize_to_another_architecture_is_refused(deploy):
    deploy()
    result, log, _ = deploy("resize", "c7i.2xlarge")
    assert result.returncode != 0
    assert "arm64" in result.stderr
    assert log == []


@posix
def test_a_resize_with_an_active_run_changes_nothing(deploy):
    deploy()
    result, log, _ = deploy("resize", "t4g.xlarge", FAIL_STEP="quiesce.sh")
    assert result.returncode != 0
    assert log == ["host quiesce.sh"]


@posix
def test_a_repeated_resize_only_confirms_the_host(deploy):
    deploy()
    result, log, _ = deploy("resize", "c7g.2xlarge")
    assert result.returncode == 0, result.stderr
    assert log == ["host checks.sh resume"]


@posix
def test_an_update_keeps_the_image_and_the_instance_type(deploy):
    deploy()
    result, _, _ = deploy(INSTANCE_TYPE="t4g.xlarge")
    assert result.returncode == 0, result.stderr
    change = deploy.read()["change"]
    assert "ParameterKey=AmiId,UsePreviousValue=true" in change
    assert "ParameterKey=InstanceType,UsePreviousValue=true" in change


@posix
def test_a_resume_starts_docker_and_the_firewall_before_the_connector(tmp_path):
    calls = tmp_path / "calls"
    _stub(tmp_path, "systemctl", f'echo "$*" >>"{calls}"')
    _stub(tmp_path, "iptables", "true")
    env = {**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}"}
    result = subprocess.run(["bash", str(AWS / "host" / "checks.sh"), "resume"], env=env, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    seen = calls.read_text().splitlines()
    assert seen.index("start docker") < seen.index("start deerflow-cloudflared")
    assert "is-active --quiet deerflow-metadata-firewall" in seen


@posix
def test_a_blank_volume_is_initialized_once(deploy):
    result, _, volumes = deploy(FAIL_STEP="setup.sh")
    assert volumes["vol-1"]["blank"] == "1"
    result, _, volumes = deploy()
    assert result.returncode == 0, result.stderr
    assert volumes["vol-1"]["blank"] == "0"


def _prepare_volume(tmp_path, probe_status, filesystem="", initialize=()):
    bin_dir = tmp_path / "volume-bin"
    bin_dir.mkdir()
    calls = tmp_path / "volume-calls"
    export = f"TYPE={filesystem}\\nLABEL=deerflow-data" if filesystem else ""
    _stub(bin_dir, "blkid", f"""case "$*" in *"-p "*) printf '{export}\\n'; exit {probe_status} ;; *) echo uuid-1 ;; esac""")
    for name in ("mkfs.ext4", "mount"):
        _stub(bin_dir, name, f'echo {name} >>"{calls}"')
    _stub(bin_dir, "mountpoint", "exit 1")
    _stub(bin_dir, "findmnt", "echo uuid-1")
    device = tmp_path / "device"
    device.touch()
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "DEVICE": str(device), "FSTAB": str(tmp_path / "fstab"), "DATA_DIR": str(tmp_path / "data")}
    (tmp_path / "fstab").touch()
    result = subprocess.run(["bash", str(AWS / "host" / "prepare-volume.sh"), "vol-1", *initialize], env=env, capture_output=True, text=True, timeout=60)
    return result, calls.read_text().split() if calls.exists() else []


@posix
@pytest.mark.parametrize(
    ("status", "filesystem", "initialize"),
    [(8, "", ("initialize",)), (4, "", ("initialize",)), (2, "", ()), (0, "xfs", ("initialize",))],
)
def test_a_volume_that_is_not_proven_blank_or_ours_is_left_alone(tmp_path, status, filesystem, initialize):
    result, calls = _prepare_volume(tmp_path, status, filesystem, initialize)
    assert result.returncode != 0
    assert calls == []


@posix
@pytest.mark.parametrize(("status", "filesystem", "initialize", "expected"), [(2, "", ("initialize",), ["mkfs.ext4", "mount"]), (0, "ext4", (), ["mount"])])
def test_a_new_blank_volume_and_our_filesystem_are_mounted(tmp_path, status, filesystem, initialize, expected):
    result, calls = _prepare_volume(tmp_path, status, filesystem, initialize)
    assert result.returncode == 0, result.stderr
    assert calls == expected


DENY_NAME = "deerflow-breaker-deny-11111111-1111-4111-8111-111111111111"
NEW_DENY = "deerflow-breaker-deny-22222222-2222-4222-8222-222222222222"


def _metered_site(deploy, **state):
    """A site whose alarm a bootstrap already moved to the meter, at 10 dollars."""
    deploy.change(alarm_def=spend_alarm.alarm(10.0, "arn:breaker"), **state)


@posix
def test_reset_removes_the_deny_last(deploy):
    _metered_site(deploy, denies=[DENY_NAME], alarm="ALARM")
    result, log, _ = deploy(script="breaker-reset.sh")
    assert result.returncode == 0, result.stderr
    assert log == ["set-alarm-state", f"delete {DENY_NAME}"]


@posix
@pytest.mark.parametrize(
    "broken",
    [
        {"FAIL_OP": "ssm get-parameter"},
        {"FAIL_OP": "cloudwatch set-alarm-state"},
        {"SET_OK_BY_HAND": "1"},
        {"FAIL_OP": "cloudwatch describe-alarms"},
        {"FAIL_OP": "cloudwatch describe-alarm-history"},
        {"FAIL_OP": "cloudwatch get-metric-statistics"},
        {"FAIL_OP": "cloudwatch get-metric-data"},
        {"FAIL_OP": "bedrock list-inference-profiles"},
        {"FAIL_OP": "iam list-role-policies"},
        {"ALARM_AFTER_RESET": "ALARM"},
        {"ESTIMATE": "25.0"},
        {"ESTIMATE": "10.0", "POINT": "1"},
        {"POINT": "10"},
        {"POINT": "none"},
        {"POINT_AGE": "600"},
        {"METRIC_STATUS": "PartialData"},
        {"METRIC_STATUS": "InternalError"},
    ],
)
def test_a_reset_that_cannot_verify_the_alarm_keeps_the_deny(deploy, broken):
    _metered_site(deploy, denies=[DENY_NAME], alarm="ALARM")
    result, _, _ = deploy(script="breaker-reset.sh", **broken)
    assert result.returncode != 0
    assert deploy.read()["denies"] == [DENY_NAME]


@posix
def test_a_reset_refuses_an_alarm_that_does_not_hold_the_stored_cap_and_writes_nothing(deploy):
    _metered_site(deploy, denies=[DENY_NAME], alarm="ALARM")
    deploy.change(alarm_def=spend_alarm.alarm(0.000001, "arn:breaker"))
    result, log, _ = deploy(script="breaker-reset.sh")
    assert result.returncode != 0 and "at the stored cap" in result.stderr
    assert log == [] and deploy.read()["denies"] == [DENY_NAME]


@posix
def test_a_reset_removes_only_the_breakers_own_policies(deploy):
    others = ["deerflow-breaker-denylist-maintenance", "deerflow-breaker-deny-old", f"{DENY_NAME}-copy"]
    _metered_site(deploy, denies=[*others, "deerflow-breaker-deny", DENY_NAME], alarm="ALARM")
    result, _, _ = deploy(script="breaker-reset.sh")
    assert result.returncode == 0, result.stderr
    assert deploy.read()["denies"] == others


@posix
@pytest.mark.parametrize("interrupted", [{}, {"INTERRUPTED_AT_DELETE": "1"}])
def test_a_trip_during_the_reset_is_not_cleared(deploy, interrupted):
    _metered_site(deploy, denies=[DENY_NAME], alarm="ALARM")
    result, _, _ = deploy(script="breaker-reset.sh", TRIPS_DURING_DELETE="1", **interrupted)
    assert result.returncode != 0
    assert deploy.read()["denies"] == [NEW_DENY]


@posix
def test_a_late_trip_keeps_the_denies_that_are_left(deploy):
    second = DENY_NAME.replace("1", "4")
    _metered_site(deploy, denies=[DENY_NAME, second], alarm="ALARM")
    result, _, _ = deploy(script="breaker-reset.sh", TRIPS_DURING_DELETE="1")
    assert result.returncode != 0
    assert deploy.read()["denies"] == [second, NEW_DENY]


# The alarm a site has before its first bootstrap: the same cap, another metric.
LEGACY = {"AlarmName": "deerflow-daily-spend", "Metrics": [{"Id": "spend"}], "Threshold": 10.0, "ComparisonOperator": "GreaterThanOrEqualToThreshold", "ActionsEnabled": True, "AlarmActions": ["arn:breaker"]}


@posix
@pytest.mark.parametrize(("script", "arguments"), [("breaker-reset.sh", ()), ("accept.sh", ("breaker",))])
def test_only_bootstrap_replaces_another_alarm_definition(deploy, script, arguments):
    deploy()
    deploy.change(alarm_def=LEGACY, denies=[DENY_NAME] if not arguments else [])
    result, log, _ = deploy(*arguments, script=script)
    assert result.returncode != 0 and "bootstrap-iam.sh" in result.stderr
    assert [entry for entry in log if not entry.startswith("host ")] == []
    assert deploy.read()["alarm_def"] == LEGACY


@posix
@pytest.mark.parametrize(("script", "arguments"), [("bootstrap-iam.sh", ()), ("breaker-reset.sh", ()), ("accept.sh", ("breaker",))])
def test_an_old_python_stops_an_owner_script_before_any_change(deploy, tmp_path, script, arguments):
    deploy()
    _metered_site(deploy)
    _stub(tmp_path, "python3", f'case "$*" in *version_info*) exit 1 ;; esac\nexec "{sys.executable}" "$@"')
    result, log, _ = deploy(*arguments, script=script, **OWNER)
    assert result.returncode != 0 and "Python 3.11" in result.stderr
    assert log == []


OWNER = {"DAILY_CAP_USD": "30", "BUDGET_EMAIL": "x@example.test"}


def _bootstrap(deploy, **extra):
    return deploy(script="bootstrap-iam.sh", **{**OWNER, **extra})


def _cut_over(state) -> bool:
    return state["threshold"] == 30 and state["alarm_def"]["MetricName"] == "EstimatedDailyDollars" and state["alarm"] == "OK"


@posix
def test_bootstrap_proves_the_meter_before_it_moves_the_alarm_and_widens_the_role(deploy):
    result, log, _ = _bootstrap(deploy)
    assert result.returncode == 0, result.stderr
    order = [log.index(entry) for entry in ("put-targets", "paid-call", "put daily-cap", "put-alarm 30", "set-alarm-state", "instance-policy", "update-budget", "put model-arns")]
    assert order == sorted(order) and log.count("paid-call") == 10
    state = deploy.read()
    assert _cut_over(state)
    assert json.loads(state["params"]["model-arns"]) == ARNS
    assert state["params"]["sonnet-profile-arn"] == "x"  # kept for the application undo
    assert state["budget"]["BudgetLimit"]["Amount"] == "1018" and state["budget"]["CostFilters"] == {"TagKeyValue": ["user:app$deerflow"]}
    assert "CalculatedSpend" not in state["budget"]
    assert json.loads(state["instance_policy"])["Statement"][0]["Resource"] == list(ARNS.values())

    again, log, _ = _bootstrap(deploy)
    assert again.returncode == 0, again.stderr
    assert "paid-call" not in log
    assert "update-budget" not in log  # an update resets the calculated spend


@posix
def test_the_lambda_roles_log_only_to_their_own_groups(deploy):
    assert _bootstrap(deploy)[0].returncode == 0
    attached = deploy.read()["role_policies"]
    for name in ("breaker", "meter"):
        role = [json.dumps(attached[f"deerflow-{name}"])]
        for suffix, allowed in (("", True), ("-other", False)):
            group = f"arn:aws:logs:us-east-1:111122223333:log-group:/aws/lambda/deerflow-{name}{suffix}"
            for action, resource in (("CreateLogGroup", group), ("CreateLogStream", f"{group}:log-stream:x"), ("PutLogEvents", f"{group}:log-stream:x")):
                assert _allowed(role, {"action": f"logs:{action}", "resource": resource, "context": {}}) is allowed, (name, suffix, action)


@posix
def test_the_proof_states_a_cost_no_tokenizer_can_exceed(deploy):
    result, _, _ = _bootstrap(deploy)
    assert result.returncode == 0, result.stderr
    stated = float(re.search(r"(?:at most|bounded at) ([\d.]+)", result.stdout)[1])
    # Every byte of text a token, written to cache, and the whole output used.
    every_byte = 0.0
    for request in deploy.read()["requests"]:
        rates = SHORT_PRICES[request["modelId"].rsplit("/", 1)[1]]
        size = sum(len(block.get("text", "").encode()) for block in request["messages"][0]["content"])
        every_byte += (size * rates["cache_write"] + request["inferenceConfig"]["maxTokens"] * rates["output"]) / 1e6
    assert every_byte <= stated <= 0.50


@posix
def test_a_proof_batch_bounded_above_the_ceiling_is_not_sent(deploy, tmp_path):
    prove = tmp_path / "scripts" / "breaker" / "prove.py"
    source = prove.read_text(encoding="utf-8")
    assert "PREFIX_WORDS = 1400" in source
    prove.write_text(source.replace("PREFIX_WORDS = 1400", "PREFIX_WORDS = 2000"), encoding="utf-8")
    result, log, _ = _bootstrap(deploy)
    assert result.returncode != 0 and "above the ceiling of 0.50" in result.stderr
    assert "paid-call" not in log and deploy.read()["threshold"] == 10.0


@posix
def test_bootstrap_creates_the_profiles_and_the_meter_on_an_empty_account(deploy):
    deploy.change(profiles={}, lambdas={}, roles=[], params={})
    result, log, _ = _bootstrap(deploy)
    assert result.returncode == 0, result.stderr
    assert [entry for entry in log if entry.startswith("create-profile")] == [f"create-profile {model['profile_name']}" for model in MODELS]
    assert _cut_over(deploy.read())


@posix
@pytest.mark.parametrize(
    "failing",
    [
        "bedrock list-inference-profiles",
        "bedrock get-inference-profile",
        "iam put-role-policy",
        "lambda create-function",
        "events put-targets",
        "lambda get-function-configuration",
        "ssm put-parameter",
        "lambda invoke",
        "cloudwatch get-metric-statistics",
        "cloudwatch get-metric-data",
        "cloudwatch put-metric-alarm",
        "cloudwatch set-alarm-state",
        "cloudwatch describe-alarms",
        "iam create-policy-version",
        "budgets update-budget",
    ],
)
def test_bootstrap_stopped_anywhere_keeps_a_cutoff_and_finishes_on_the_next_run(deploy, failing):
    stopped, _, _ = _bootstrap(deploy, FAIL_OP=failing)
    assert stopped.returncode != 0
    state = deploy.read()
    # The old alarm stays until the new one is written, and the role widens only
    # after the new one is armed.
    assert state["threshold"] in (10.0, 30)
    if state["instance_policy"] != "two models":
        assert _cut_over(state)

    again, _, _ = _bootstrap(deploy)
    assert again.returncode == 0, again.stderr
    assert _cut_over(deploy.read()) and deploy.read()["calls"] == 10


@posix
def test_a_batch_that_died_between_calls_is_not_paid_again_without_the_owner(deploy):
    stopped, _, _ = _bootstrap(deploy, FAIL_OP="bedrock-runtime converse")
    assert stopped.returncode != 0
    again, log, _ = _bootstrap(deploy)
    assert again.returncode != 0 and "NEW_PROOF_BATCH=1" in again.stderr
    assert "paid-call" not in log and deploy.read()["threshold"] == 10.0
    approved, _, _ = _bootstrap(deploy, NEW_PROOF_BATCH="1")
    assert approved.returncode == 0, approved.stderr


@posix
@pytest.mark.parametrize(
    "broken",
    [{"NO_CACHE": "1"}, {"OTHER_TRAFFIC": "7"}],
)
def test_a_proof_that_does_not_hold_stops_before_the_cutover(deploy, broken):
    stopped, log, _ = _bootstrap(deploy, **broken)
    assert stopped.returncode != 0 and "NEW_PROOF_BATCH=1" in stopped.stderr
    assert log.count("paid-call") == 10
    state = deploy.read()
    assert state["threshold"] == 10.0 and state["instance_policy"] == "two models" and state["params"]["daily-cap"] == "10"
    again, log, _ = _bootstrap(deploy, **broken)
    assert again.returncode != 0 and "paid-call" not in log


@posix
@pytest.mark.parametrize("broken", [{"POINT": "3"}, {"POINT": "none"}, {"POINT_AGE": "600"}, {"ALARM_AFTER_RESET": "ALARM"}, {"SET_OK_BY_HAND": "1"}, {"PROFILE_SOURCE": "anthropic.claude-haiku-5-5"}])
def test_the_role_is_not_widened_without_a_publishing_meter_and_an_ok_alarm(deploy, broken):
    result, log, _ = _bootstrap(deploy, **broken)
    assert result.returncode != 0
    assert "instance-policy" not in log and "put model-arns" not in log


@posix
def test_an_interrupted_cap_change_is_finished_by_bootstrap_not_by_reset(deploy):
    assert _bootstrap(deploy)[0].returncode == 0
    stopped, _, _ = _bootstrap(deploy, DAILY_CAP_USD="40", FAIL_OP="cloudwatch put-metric-alarm")
    assert stopped.returncode != 0 and deploy.read()["params"]["daily-cap"] == "40"
    deploy.change(denies=[DENY_NAME])
    refused, log, _ = deploy(script="breaker-reset.sh")
    assert refused.returncode != 0 and log == []

    finished, log, _ = _bootstrap(deploy, DAILY_CAP_USD="40")
    assert finished.returncode == 0 and "paid-call" not in log, finished.stderr
    assert deploy.read()["denies"] == [DENY_NAME]
    reset, _, _ = deploy(script="breaker-reset.sh")
    assert reset.returncode == 0, reset.stderr
    assert deploy.read()["denies"] == [] and deploy.read()["threshold"] == 40


@posix
@pytest.mark.parametrize("account", [{"FAKE_ACCOUNT": "999999999999"}, {"EXPECTED_ACCOUNT_ID": ""}, {"FAKE_ACCOUNT": "999999999999", "ACCOUNT_CHECKED": "1"}])
@pytest.mark.parametrize(
    ("script", "arguments"),
    [
        ("deploy.sh", ()),
        ("deploy.sh", ("rollback", "snap-9")),
        ("deploy.sh", ("connector",)),
        ("teardown.sh", ()),
        ("restore.sh", ("snap-1",)),
        ("backup.sh", ()),
        ("pause.sh", ()),
        ("breaker-reset.sh", ()),
        ("breaker/put-alarm.sh", ("10",)),
        ("bootstrap-iam.sh", ()),
    ],
)
def test_nothing_changes_in_another_account(deploy, tmp_path, script, arguments, account):
    deploy()
    deploy(script="backup.sh")
    deploy.change(denies=[DENY_NAME])
    result, log, volumes = deploy(*arguments, script=script, CONFIRM="deerflow", DAILY_CAP_USD="10", BUDGET_EMAIL="x@example.test", **account)
    assert result.returncode != 0
    assert "account" in result.stderr
    assert log == []
    assert list(volumes) == ["vol-1"]


@posix
@pytest.mark.parametrize("script", ["deploy.sh", "teardown.sh", "pause.sh"])
def test_a_stack_that_is_not_ours_is_not_touched(deploy, script):
    deploy()
    deploy.change(owner="someone-else")
    result, log, _ = deploy(script=script, CONFIRM="deerflow")
    assert result.returncode != 0
    assert log == []


@posix
def test_deploy_needs_the_session_manager_plugin_before_it_creates_anything(deploy, tmp_path):
    (tmp_path / "session-manager-plugin").unlink()
    result, log, _ = deploy(PATH=f"{tmp_path}{os.pathsep}/usr/bin{os.pathsep}/bin")
    assert result.returncode != 0
    assert "session-manager-plugin" in result.stderr
    assert log == []


# ── Acceptance checks: each one must fail on a broken target ────────────────

LOGIN = "https://team.cloudflareaccess.com/cdn-cgi/access/login/app.example.test?kid=aud123&redirect_url=%2F"


@posix
@pytest.mark.parametrize(
    ("location", "status", "passes"),
    [
        (LOGIN, "302", True),
        (LOGIN, "200", False),
        (LOGIN.replace("cloudflareaccess.com/", "cloudflareaccess.com.evil.test/"), "302", False),
        ("https://evil.test/?next=" + LOGIN, "302", False),
        (LOGIN.replace("kid=aud123", "kid=aud1234"), "302", False),
        (LOGIN.replace("kid=aud123", "kid=other&x=kid=aud123"), "302", False),
        (LOGIN.replace("/cdn-cgi/access/login/", "/other/"), "302", False),
    ],
)
def test_public_check_requires_this_applications_login(deploy, location, status, passes):
    deploy()
    result, _, _ = deploy("public", script="accept.sh", CURL_LOCATION=location, CURL_STATUS=status)
    assert (result.returncode == 0) is passes, result.stdout + result.stderr


def _ingress(change=lambda rules: None):
    access = {"required": True, "teamName": "team", "audTag": ["aud123"]}
    rules = [{"hostname": "app.example.test", "service": "http://127.0.0.1:2026", "originRequest": {"access": access}}, {"service": "http_status:404"}]
    change(rules)
    return {"ingress": rules}


@pytest.mark.parametrize(
    ("change", "passes"),
    [
        (lambda rules: None, True),
        (lambda rules: rules.insert(0, {"service": "http://127.0.0.1:2026"}), False),
        (lambda rules: rules[-1].update(service="http://127.0.0.1:2026"), False),
        (lambda rules: rules[0].update(hostname="other.example.test"), False),
        (lambda rules: rules[0].update(service="http://127.0.0.1:8001"), False),
        (lambda rules: rules[0]["originRequest"]["access"].update(audTag=["aud123", "other"]), False),
        (lambda rules: rules[0]["originRequest"]["access"].update(teamName="other"), False),
        (lambda rules: rules[0].pop("originRequest"), False),
    ],
)
def test_ingress_check_requires_exactly_the_two_rules(tmp_path, change, passes):
    config = tmp_path / "config.yml"
    config.write_text(yaml.safe_dump(_ingress(change)), encoding="utf-8")
    result = subprocess.run([sys.executable, str(AWS / "host" / "check_ingress.py"), str(config), "app.example.test", "team", "aud123"], capture_output=True, text=True, timeout=60)
    assert (result.returncode == 0) is passes, result.stderr


@posix
@pytest.mark.parametrize("broken", [{"INBOUND_RULES": "1"}, {"PUBLIC_IP": "127.0.0.1"}, {"FAIL_STEP": "bash /opt/deer-flow/deploy/aws/host/checks.sh ingress"}])
def test_pre_check_fails_on_an_open_instance_or_a_bad_connector(deploy, broken):
    deploy()
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        ports = str(listener.getsockname()[1])
        healthy, _, _ = deploy("pre", script="accept.sh", CLOSED_PORTS=ports)
        result, _, _ = deploy("pre", script="accept.sh", CLOSED_PORTS=ports, **broken)
    assert healthy.returncode == 0, healthy.stderr
    assert result.returncode != 0


@posix
def test_breaker_check_passes_when_every_model_is_denied_and_answers_again(deploy):
    deploy()
    _metered_site(deploy)
    result, log, _ = deploy("breaker", script="accept.sh")
    assert result.returncode == 0, result.stderr
    assert log.index("put-alarm 1e-06") < log.index("put-alarm 10") < log.index("set-alarm-state")
    assert deploy.read()["denies"] == []


@posix
@pytest.mark.parametrize("broken", ["command fails", "repeats one model"])
@pytest.mark.parametrize(("probe", "message"), [(1, "must answer first"), (2, "to be denied"), (3, "to answer again")])
def test_breaker_check_needs_every_model_from_a_probe_that_succeeded(deploy, broken, probe, message):
    deploy()
    _metered_site(deploy)
    result, _, _ = deploy("breaker", script="accept.sh", BROKEN=broken, BROKEN_FROM=str(probe))
    assert result.returncode != 0 and message in result.stderr


@posix
def test_breaker_check_fails_when_the_models_still_answer(deploy):
    deploy()
    _metered_site(deploy)
    result, log, _ = deploy("breaker", script="accept.sh", DENY_IGNORED="1")
    assert result.returncode != 0
    assert "all 5 models to be denied" in result.stderr
    assert "delete deerflow-breaker-deny-33333333-3333-4333-8333-333333333333" in log


@posix
def test_reboot_check_compares_what_was_recorded_before(deploy):
    deploy()
    result, log, _ = deploy("reboot", script="accept.sh")
    assert result.returncode == 0, result.stderr
    assert log.index("host restore_marker.py") < log.index("reboot") < log.index("host is-active deerflow-cloudflared")


@posix
@pytest.mark.parametrize("broken", [{"NO_REBOOT": "1"}, {"FAIL_STEP": "restore_marker.py"}, {"FAIL_STEP": "is-active deerflow-cloudflared"}])
def test_reboot_check_fails_on_a_broken_target(deploy, broken):
    deploy()
    result, _, _ = deploy("reboot", script="accept.sh", **broken)
    assert result.returncode != 0


@contextlib.contextmanager
def _http(respond):
    """Serve `respond(path, body, headers) -> (status, headers, bytes)`; a GET has no body."""

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self._reply(json.loads(self.rfile.read(int(self.headers["Content-Length"]) or 0) or b"{}"))

        def do_GET(self):
            self._reply(None)

        def _reply(self, request):
            status, headers, body = respond(self.path, request, self.headers)
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


DENIED = (403, {"x-amzn-errortype": "AccessDeniedException"}, b'{"message": "with an explicit deny"}')
ANSWER = (
    200,
    {"Content-Type": "application/json"},
    json.dumps({"output": {"message": {"role": "assistant", "content": [{"text": "a"}]}}, "stopReason": "end_turn", "usage": {"inputTokens": 1, "outputTokens": 1, "totalTokens": 2}, "metrics": {"latencyMs": 1}}).encode(),
)


def _container_script(name: str, *arguments, cwd=None, **env):
    """Run a host check the way checks.sh does, with no real AWS credentials."""
    clean = {key: value for key, value in os.environ.items() if not key.startswith("AWS_")}
    clean.update(AWS_ACCESS_KEY_ID="x", AWS_SECRET_ACCESS_KEY="x", AWS_CONFIG_FILE=os.devnull, AWS_SHARED_CREDENTIALS_FILE=os.devnull, AWS_MAX_ATTEMPTS="1", NO_PROXY="*", no_proxy="*", **env)
    return subprocess.run([sys.executable, str(AWS / "host" / name), *arguments], cwd=cwd, env=clean, capture_output=True, text=True, timeout=120)


def _gateway_stream(fault):
    turns = []

    def respond(path, body, headers):
        if path.startswith("/model/"):
            return ANSWER if fault == "direct call allowed" else DENIED
        assert headers["X-DeerFlow-Internal-Token"] == "secret"
        assert headers["X-CSRF-Token"] and headers["X-CSRF-Token"] in headers["Cookie"]
        if path == "/api/threads":
            return 200, {"Content-Type": "application/json"}, b'{"thread_id": "t1"}'
        if path == "/api/threads/t1/runs/r1":
            run = {"status": "error", "error": REFUSAL} if fault == "model refused" else {"status": "success"}
            return 200, {"Content-Type": "application/json"}, json.dumps(run).encode()
        prompt = body["input"]["messages"][0]["content"]
        nonce = re.search(r"echo (\w+)-", prompt)
        turns.append(prompt)
        tools = []
        if nonce and fault not in ("no tool call", "model refused"):
            results = [f"{nonce[1]}-{number}" for number in (42, 291, 2034, 14235)]
            if fault == "too few tool calls":
                results = results[:3]
            if fault == "tool did not run":
                results = ["command not found"] * len(results)
            tools = [{"type": "tool", "content": result, "status": "error" if fault == "tool error" else "success"} for result in results]
        chunks = [{"type": "AIMessageChunk", "id": "m1", "content": text} for text in ("do", "ne")]
        if fault == "one block" or (fault == "no second answer" and not nonce) or (fault == "short first answer" and nonce):
            chunks = chunks[:1]
        if fault == "no first answer" and nonce:
            chunks = []
        events = [("messages", [tool, {}]) for tool in tools] + [("messages", [chunk, {}]) for chunk in chunks]
        if fault == "run error":
            events.append(("error", {"message": "boom"}))
        if fault != "stream cut":
            events.append(("end", None))
        stream = "".join(f"event: {event}\ndata: {json.dumps(data)}\n\n" for event, data in events)
        return 200, {"Content-Type": "text/event-stream", "Content-Location": "/api/threads/t1/runs/r1"}, stream.encode()

    return respond


# A refused model call ends the run in error and sends no `error` frame.
REFUSAL = "ValidationException: tools.8 is refused"


def _site_config(tmp_path, models):
    (tmp_path / "config.yaml").write_text(yaml.safe_dump({"models": models}), encoding="utf-8")


# What the check must say when it refuses, or None when it passes.
CHAT_FAULTS = {
    None: None,
    "no tool call": "no successful tool call",
    "tool error": "no successful tool call",
    "tool did not run": "no successful tool call",
    "too few tool calls": "3 successful tool calls, not four",
    "one block": "the second turn did not stream an answer",
    # A one-sentence answer may arrive in one piece; only the long turn shows streaming.
    "short first answer": None,
    "no first answer": "no answer arrived",
    "no second answer": "the second turn did not stream an answer",
    "run error": "the run failed",
    "model refused": f"the run failed: error: {REFUSAL}",
    "stream cut": "the stream did not end",
    "direct call allowed": "the role can call",
}


@pytest.mark.parametrize("fault", CHAT_FAULTS)
def test_chat_check(tmp_path, fault):
    _site_config(tmp_path, [{"name": "m", "base_model_id": "vendor.m"}])
    with _http(_gateway_stream(fault)) as url:
        result = _container_script("check_chat.py", cwd=tmp_path, ORIGIN=url, DEER_FLOW_INTERNAL_AUTH_TOKEN="secret", AWS_ENDPOINT_URL_BEDROCK_RUNTIME=url)
    reason = CHAT_FAULTS[fault]
    assert (result.returncode == 0) is (reason is None), result.stdout + result.stderr
    assert reason is None or reason in result.stderr, result.stderr


UNAUTHORIZED = (403, DENIED[1], b'{"message": "not authorized"}')
# A stream that opens and holds nothing.
STREAM = (200, {"Content-Type": "application/vnd.amazon.eventstream"}, b"")


@pytest.mark.parametrize(
    ("plain", "stream", "word"),
    [(ANSWER, STREAM, "answers"), (DENIED, DENIED, "denied"), (ANSWER, DENIED, "mixed"), (UNAUTHORIZED, UNAUTHORIZED, None), (ANSWER, UNAUTHORIZED, None)],
)
def test_model_check(tmp_path, plain, stream, word):
    _site_config(tmp_path, [{"name": "m", "model": "profile-1"}])
    with _http(lambda path, *rest: stream if path.endswith("converse-stream") else plain) as url:
        result = _container_script("check_models.py", cwd=tmp_path, AWS_ENDPOINT_URL_BEDROCK_RUNTIME=url)
    assert (result.returncode == 0) is (word is not None), result.stderr
    assert result.stdout == (f"MODEL m {word}\n" if word else "")


@pytest.mark.parametrize("damage", [None, "restore-marker.bin", "restore-marker.enc"])
def test_restore_marker_check(tmp_path, damage):
    written = _container_script("restore_marker.py", "write", DEER_FLOW_HOME=str(tmp_path), DEER_FLOW_CREDENTIALS_KEY="")
    assert written.returncode == 0, written.stderr
    if damage:
        (tmp_path / damage).write_bytes(b"damaged")
    result = _container_script("restore_marker.py", "verify", written.stdout.split()[1], DEER_FLOW_HOME=str(tmp_path), DEER_FLOW_CREDENTIALS_KEY="")
    assert (result.returncode == 0) is (damage is None), result.stderr


SANDBOX_PROVIDER = """
import os, subprocess


class Sandbox:
    def execute_command(self, command):
        environment = {"PATH": os.environ["SANDBOX_PATH"], "http_proxy": os.environ["PROXY"], "FAULT": os.environ.get("FAULT", "")}
        if environment["FAULT"] == "leaked credentials":
            environment["AWS_ACCESS_KEY_ID"] = "x"
        return subprocess.run(["bash", "-c", command], env=environment, capture_output=True, text=True, timeout=60).stdout


class Provider:
    def acquire(self, *args, **kwargs):
        return "s"

    def get(self, sandbox_id):
        return Sandbox()

    def release(self, sandbox_id):
        pass


def get_sandbox_provider():
    return Provider()
"""

# A sandbox has no route out except the proxy.
SANDBOX_CURL = """
import os, subprocess, sys

args, fault, url = sys.argv[1:], os.environ["FAULT"], next(a for a in sys.argv[1:] if a.startswith("http"))
direct = "*" in args
if url.startswith("https://pypi.org"):
    print("CODE=200", end="")
elif direct:
    print("CODE=200" if fault == "direct route" else "CODE=000", end="")
elif fault in ("proxy dead", "proxy forwards", "target answers 403"):
    print({"proxy dead": "CODE=000", "proxy forwards": "ok\\nCODE=200", "target answers 403": "Forbidden\\nCODE=403"}[fault], end="")
else:
    os.execv(os.environ_get_curl, ["curl", *args])
"""


@contextlib.contextmanager
def _sandbox_proxy():
    """The sandbox network proxy itself, so that its refusals are the real ones."""
    loop = asyncio.new_event_loop()
    server = loop.run_until_complete(asyncio.start_server(network_proxy.handle_proxy, "127.0.0.1", 0))
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
    finally:
        loop.call_soon_threadsafe(server.close)
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=10)


@posix
@pytest.mark.parametrize("fault", [None, "proxy dead", "proxy forwards", "target answers 403", "direct route", "blind tcp probe", "leaked credentials"])
def test_sandbox_check(tmp_path, fault):
    package = tmp_path / "stub" / "deerflow" / "sandbox"
    package.mkdir(parents=True)
    (package / "__init__.py").touch()
    (package.parent / "__init__.py").touch()
    (package / "sandbox_provider.py").write_text(SANDBOX_PROVIDER, encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (tmp_path / "curl.py").write_text(SANDBOX_CURL.replace("os.environ_get_curl", repr(shutil.which("curl"))), encoding="utf-8")
    _stub(bin_dir, "curl", f'exec "{sys.executable}" "{tmp_path / "curl.py"}" "$@"')
    with socket.socket() as target, _sandbox_proxy() as proxy:
        target.bind(("127.0.0.1", 0))
        target.listen(20)
        # `timeout` is the TCP probe: only the proxy's address can be opened.
        _stub(bin_dir, "timeout", f'[ "$FAULT" = "direct route" ] && exit 0\n[ "$FAULT" != "blind tcp probe" ] && [[ "$*" == *"/{proxy.rsplit(":", 1)[1]}"* ]]')
        url = f"http://127.0.0.1:{target.getsockname()[1]}/health"
        result = _container_script("check_sandbox.py", url, PYTHONPATH=str(tmp_path / "stub"), SANDBOX_PATH=f"{bin_dir}{os.pathsep}/usr/bin{os.pathsep}/bin", PROXY=proxy, FAULT=fault or "")
    assert (result.returncode == 0) is (fault is None), result.stdout + result.stderr


@posix
@pytest.mark.parametrize("fault", [None, "nginx cannot run wget", "nginx reaches metadata"])
def test_nginx_metadata_check_needs_a_working_probe(tmp_path, fault):
    _stub(
        tmp_path,
        "docker",
        """case "$*" in
inspect*) echo 172.30.0.2 ;;
*"localhost:2026/health"*) [ "$FAULT" != "nginx cannot run wget" ] ;;
*169.254.169.254*wget* | *wget*169.254.169.254*) [ "$FAULT" = "nginx reaches metadata" ] ;;
esac""",
    )
    env = {**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}", "FAULT": fault or ""}
    result = subprocess.run(["bash", str(AWS / "host" / "checks.sh"), "sandbox"], env=env, capture_output=True, text=True, timeout=60)
    assert (result.returncode == 0) is (fault is None), result.stderr


# ── Publication ─────────────────────────────────────────────────────────────


def _repo(tmp_path, commits):
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.test", *args], check=True, capture_output=True)

    git("init", "-q", "-b", "main")
    git("commit", "-q", "--allow-empty", "-m", "base")
    git("branch", "base")
    for message, files in commits:
        for path, text in files.items():
            target = repo / path
            if text is None:
                target.unlink()
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(text, encoding="utf-8")
        git("add", "-A")
        git("commit", "-q", "--allow-empty", "-m", message)
    return repo


@posix
@pytest.mark.parametrize(
    ("commits", "strings", "passes"),
    [
        ([("code", {"a.txt": "hello"})], "secret.example\n", True),
        ([("code", {"a.txt": "see Secret.Example"})], "secret.example\n", False),
        ([("add", {"a.txt": "secret.example"}), ("remove", {"a.txt": None})], "secret.example\n", False),
        ([("about secret.example", {"a.txt": "hello"})], "secret.example\n", False),
        ([("add", {"docs/deploy/deerflow-aws-design.md": "x"}), ("remove", {"docs/deploy/deerflow-aws-design.md": None})], "secret.example\n", False),
        ([("code", {"a.txt": "hello"})], "", False),
        ([("code", {"a.txt": "hello"})], "\n# comment only\n", False),
        ([("code", {"a.txt": "hello"})], None, False),
    ],
)
def test_publish_check(tmp_path, commits, strings, passes):
    repo = _repo(tmp_path, commits)
    listed = tmp_path / "private.txt"
    if strings is not None:
        listed.write_text(strings, encoding="utf-8")
    result = subprocess.run(["bash", str(AWS / "check-publish.sh"), "base", "HEAD"], cwd=repo, env={**os.environ, "PRIVATE_STRINGS": str(listed)}, capture_output=True, text=True, timeout=60)
    assert (result.returncode == 0) is passes, result.stdout + result.stderr
    assert "secret.example" not in (result.stdout + result.stderr).lower()


# ── Company knowledge ───────────────────────────────────────────────────────

KNOWLEDGE_DIR = "/var/lib/deerflow-knowledge"


def test_the_sandbox_reads_the_knowledge_release_and_cannot_write_it():
    mounts = yaml.safe_load(_rendered())["sandbox"]["mounts"]
    assert mounts == [{"host_path": f"{KNOWLEDGE_DIR}/live", "container_path": "/mnt/knowledge", "read_only": True}]


def test_the_web_query_rule_is_in_the_prompt_of_every_agent_with_web_tools():
    config = yaml.safe_load(_rendered())
    lead = PromptOverlay.model_validate(config["lead_prompt_overlay"]).append
    subagents = SubagentsAppConfig.model_validate(config["subagents"])
    assert "/mnt/knowledge" in lead and "web search query or a URL" in lead
    # The general-purpose subagent inherits the web tools and not the lead prompt.
    assert subagents.agents["general-purpose"].prompt_overlay.append == lead


def _tree(root: Path) -> dict[str, tuple]:
    """Every entry under root: its kind, what it holds and, for files and directories, its mode."""
    entries = {}
    for path in sorted([root, *root.rglob("*")]):
        name = str(path.relative_to(root))
        if path.is_symlink():
            entries[name] = ("link", os.readlink(path))
        elif path.is_dir():
            entries[name] = ("dir", stat.S_IMODE(path.stat().st_mode))
        else:
            entries[name] = ("file", stat.S_IMODE(path.stat().st_mode), path.read_bytes())
    return entries


def _mount_step(root: Path):
    # A strict umask, because the sandbox user must still read what root creates.
    command = ["bash", "-c", 'umask 077; exec "$@"', "_", sys.executable, str(AWS / "host" / "knowledge_mount.py"), str(root)]
    return subprocess.run(command, capture_output=True, text=True, timeout=60)


# The same layout as `releases/empty` of the exporter's host script.
EMPTY_RELEASE = {
    "releases": ("dir", 0o755),
    "releases/empty": ("dir", 0o755),
    "releases/empty/RELEASE": ("file", 0o644, b"empty\n"),
    "releases/empty/content": ("dir", 0o755),
    "releases/empty/content/INDEX.md": ("file", 0o644, b"# Company knowledge\n\nNo documents are installed.\n"),
}


def _installed_release(root: Path, name: str) -> None:
    (root / "releases" / name / "content").mkdir(parents=True)
    (root / "releases" / name / "content" / "INDEX.md").write_text("installed\n", encoding="utf-8")


@posix
def test_a_new_host_gets_the_empty_release(tmp_path):
    root = tmp_path / "knowledge"
    result = _mount_step(root)
    assert result.returncode == 0, result.stderr
    assert "warning" not in result.stderr
    tree = _tree(root)
    assert tree["."] == ("dir", 0o755)
    assert tree["live"] == ("link", "releases/empty")
    assert {name: entry for name, entry in tree.items() if name.startswith("releases")} == EMPTY_RELEASE


@posix
def test_a_dangling_live_link_points_at_the_empty_release_and_warns(tmp_path):
    root = tmp_path / "knowledge"
    root.mkdir()
    (root / "live").symlink_to("releases/" + "a" * 40)
    result = _mount_step(root)
    assert result.returncode == 0, result.stderr
    assert "warning" in result.stderr
    assert os.readlink(root / "live") == "releases/empty"
    assert (root / "live" / "content" / "INDEX.md").is_file()


@posix
def test_an_installed_release_is_never_touched(tmp_path):
    root = tmp_path / "knowledge"
    _installed_release(root, "a" * 40)
    (root / "live").symlink_to("releases/" + "a" * 40)
    before = _tree(root)
    result = _mount_step(root)
    assert result.returncode == 0, result.stderr
    assert {name: entry for name, entry in _tree(root).items() if name not in (".", "lock")} == {name: entry for name, entry in before.items() if name != "."}


@posix
def test_the_mount_step_changes_nothing_the_second_time(tmp_path):
    root = tmp_path / "knowledge"
    assert _mount_step(root).returncode == 0
    before = _tree(root), os.lstat(root / "live").st_ino
    result = _mount_step(root)
    assert result.returncode == 0, result.stderr
    assert (_tree(root), os.lstat(root / "live").st_ino) == before


def _live_is_a_directory(root):
    (root / "live" / "content").mkdir(parents=True)


def _release_without_content(root):
    (root / "releases" / "broken").mkdir(parents=True)
    (root / "live").symlink_to("releases/broken")


@posix
@pytest.mark.parametrize("damage", [_live_is_a_directory, _release_without_content])
def test_the_mount_step_refuses_what_it_cannot_serve(tmp_path, damage):
    root = tmp_path / "knowledge"
    root.mkdir()
    damage(root)
    result = _mount_step(root)
    assert result.returncode != 0
    assert "live" in result.stderr


def test_setup_prepares_the_mount_source_before_a_config_or_a_sandbox_can_use_it():
    script = (AWS / "host" / "setup.sh").read_text(encoding="utf-8")
    step = script.index(f'\npython3 "$REPO/deploy/aws/host/knowledge_mount.py" {KNOWLEDGE_DIR}\n')
    assert step < script.index("deploy/aws/render_config.py") < script.index('bash "$REPO/deploy/aws/host/compose.sh"')


def test_the_sandbox_learns_the_knowledge_repository_from_the_deploy_setting():
    base = (REPO_ROOT / "config.example.yaml").read_text(encoding="utf-8")
    overlay = (AWS / "config.overlay.yaml").read_text(encoding="utf-8")
    values = {"ALLOWED_EMAIL_DOMAIN": "corp.example"}
    named = render_config.render(base, overlay, {**values, "KNOWLEDGE_REPO": "acme/knowledge"}, ARNS)
    assert yaml.safe_load(named)["sandbox"]["environment"] == {"KNOWLEDGE_REPO": "acme/knowledge"}
    assert yaml.safe_load(_rendered())["sandbox"]["environment"] == {"KNOWLEDGE_REPO": ""}


@posix
@pytest.mark.parametrize("repository", ["", "acme/knowledge"])
def test_deploy_gives_the_host_the_knowledge_repository(deploy, tmp_path, repository):
    host = tmp_path / "checkout"
    (host / "deploy" / "aws" / "host").mkdir(parents=True)
    (host / "deploy" / "aws" / "host" / "setup.sh").write_text(f'printf %s "$KNOWLEDGE_REPO" >"{host}/repository"\n', encoding="utf-8")
    _stub(tmp_path, "git", "true")
    result, _, _ = deploy(HOST_ROOT=str(host), KNOWLEDGE_REPO=repository)
    assert result.returncode == 0, result.stderr
    assert (host / "repository").read_text(encoding="utf-8") == repository


@posix
@pytest.mark.parametrize("repository", ["knowledge", "acme/knowledge; true", "https://github.com/acme/knowledge", "acme/know ledge"])
def test_a_bad_knowledge_repository_stops_the_deploy_before_it_changes_anything(deploy, repository):
    result, log, volumes = deploy(KNOWLEDGE_REPO=repository)
    assert result.returncode != 0
    assert "KNOWLEDGE_REPO" in result.stderr
    assert (log, volumes) == ([], {})
