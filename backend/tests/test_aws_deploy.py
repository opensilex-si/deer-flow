"""The AWS deployment under deploy/aws: model config, guards, policies and compose."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
from botocore.client import BaseClient

from deerflow.config.app_config import AppConfig
from deerflow.models import create_chat_model

REPO_ROOT = Path(__file__).resolve().parents[2]
AWS = REPO_ROOT / "deploy" / "aws"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"aws_deploy_{name}", AWS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


render_config = _load("render_config")
ARNS = {name: f"arn:aws:bedrock:us-east-1:111122223333:application-inference-profile/{name.lower()}" for name in ("SONNET_PROFILE_ARN", "HAIKU_PROFILE_ARN")}


def _rendered(values=ARNS) -> str:
    return render_config.render((REPO_ROOT / "config.example.yaml").read_text(encoding="utf-8"), (AWS / "config.overlay.yaml").read_text(encoding="utf-8"), values)


def test_render_refuses_a_missing_value():
    with pytest.raises(ValueError, match="HAIKU_PROFILE_ARN"):
        _rendered({"SONNET_PROFILE_ARN": ARNS["SONNET_PROFILE_ARN"]})


def test_both_bedrock_models_construct_offline_with_shared_admission(tmp_path, monkeypatch):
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

    models = [create_chat_model(name, app_config=config, attach_tracing=False) for name in ("claude-sonnet-5-6", "claude-haiku-5-5")]

    assert calls == []
    assert [model.model_id for model in models] == list(ARNS.values())
    assert [model.max_tokens for model in models] == [8192, 8192]
    # SDK retries would skip the request limit, so admission turns them off.
    assert [model.client.meta.config.retries["total_max_attempts"] for model in models] == [1, 1]
    assert models[0].rate_limiter is models[1].rate_limiter
    assert config.token_budget.enabled and config.token_budget.max_tokens == 1_000_000
    # The library does not know Haiku 5.5 and would turn its streaming off.
    assert [model.disable_streaming for model in models] == [False, False]
    assert config.sandbox.network.mode == "allowlist"
    assert "@sha256:" in config.sandbox.image
