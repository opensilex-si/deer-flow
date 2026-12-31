"""The AWS deployment under deploy/aws: model config, guards, policies and compose."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from fnmatch import fnmatchcase
from pathlib import Path

import pytest
import yaml
from botocore.client import BaseClient

from deerflow.config.app_config import AppConfig
from deerflow.models import create_chat_model

REPO_ROOT = Path(__file__).resolve().parents[2]
AWS = REPO_ROOT / "deploy" / "aws"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"aws_deploy_{Path(name).name}", AWS / f"{name}.py")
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


# ── Start guard and connector config ────────────────────────────────────────

posix = pytest.mark.skipif(os.name == "nt", reason="host scripts are bash")


def _stub(directory: Path, name: str, body: str) -> None:
    path = directory / name
    path.write_text(f"#!/usr/bin/env bash\n{body}\n", encoding="utf-8")
    path.chmod(0o755)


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
    _stub(bin_dir, "curl", 'echo "$SETUP_STATUS"')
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


@pytest.mark.parametrize("name", ["deploy", "instance"])
def test_policy_cases_catch_a_widened_policy(name):
    documents = check_policies.policies()
    widened = json.loads(documents[name])
    widened["Statement"].append({"Effect": "Allow", "Action": "*", "Resource": "*"})
    documents[name] = json.dumps(widened)
    assert any(not case["allowed"] for case in _mismatches(documents))


# ── Spend cutoff ────────────────────────────────────────────────────────────


def test_breaker_denies_model_calls_on_the_instance_role(monkeypatch):
    handler = _load("breaker/handler")
    written = []

    class Iam:
        def put_role_policy(self, **kwargs):
            written.append(kwargs)

    monkeypatch.setenv("ROLE_NAME", "deerflow-instance")
    handler.handler({}, None, iam=Iam())

    assert [call["RoleName"] for call in written] == ["deerflow-instance"]
    assert json.loads(written[0]["PolicyDocument"]) == check_policies.DENY


def test_alarm_prices_every_token_kind_of_both_profiles():
    alarm = _load("breaker/alarm").alarm(10, {"sonnet": "s-id", "haiku": "h-id"}, "arn:fn")
    metrics = {item["Id"]: item["MetricStat"]["Metric"] for item in alarm["Metrics"] if "MetricStat" in item}
    expression = alarm["Metrics"][-1]["Expression"]

    assert len(metrics) == 8
    assert {metric["Dimensions"][0]["Value"] for metric in metrics.values()} == {"s-id", "h-id"}
    assert all(f"FILL({query_id},0)*" in expression for query_id in metrics)
    # A CloudWatch alarm takes at most 10 metrics in its expression.
    assert len(alarm["Metrics"]) <= 10
    assert alarm["Threshold"] == 10 and alarm["AlarmActions"] == ["arn:fn"]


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


# A stateful stand-in for the AWS CLI calls that deploy.sh makes.
FAKE_AWS = """
import base64, json, os, re, sys
from pathlib import Path

path = Path(os.environ["FAKE_STATE"])
state = json.loads(path.read_text()) if path.exists() else {"stack": False, "volumes": {}, "log": []}
args = sys.argv[1:]
op = " ".join(args[:2])


def option(name):
    return args[args.index(name) + 1] if name in args else ""


out, code = "", 0
query = option("--query")
if op == os.environ.get("FAIL_OP"):
    sys.exit(255)
if op == "cloudformation describe-stacks":
    code = 0 if state["stack"] else 255
    out = "i-1" if "InstanceId" in query else "ami-1"
elif op in ("cloudformation create-stack", "cloudformation update-stack"):
    state["log"].append(args[1])
    state["stack"] = True
elif op == "cloudformation delete-stack":
    state["log"].append(f"delete-stack {option('--stack-name')}")
    state["stack"] = False
    for value in state["volumes"].values():
        value["instance"] = None
elif op == "ec2 modify-instance-attribute":
    pass
elif op == "ec2 describe-instances" and "State.Name" in query:
    out = state.get("power", "running")
elif op in ("ec2 stop-instances", "ec2 start-instances"):
    state["power"] = "stopped" if "stop" in args[1] else "running"
    state["log"].append(args[1])
elif op == "ec2 delete-volume":
    state["log"].append(f"delete-volume {option('--volume-id')}")
    del state["volumes"][option("--volume-id")]
elif op == "ssm describe-instance-information":
    out = "Online"
elif op == "ec2 describe-volumes":
    if "--volume-ids" in args:
        out = state["volumes"][option("--volume-ids")]["instance"] or "None"
    else:
        tag = option("--filters").rsplit("Values=", 1)[1]
        out = "\\t".join(key for key, value in state["volumes"].items() if value["tag"] == tag)
elif op == "ec2 create-volume":
    out = f"vol-{len(state['volumes']) + 1}"
    tag = re.search(r"deerflow-data,Value=([\\w-]+)", option("--tag-specifications"))[1]
    state["volumes"][out] = {"tag": tag, "instance": None}
    state["log"].append(f"create-volume {out} {option('--snapshot-id') or 'empty'}")
elif op in ("ec2 attach-volume", "ec2 detach-volume"):
    volume = option("--volume-id")
    state["volumes"][volume]["instance"] = option("--instance-id") or None
    state["log"].append(f"{args[1]} {volume}")
elif op == "ec2 create-tags":
    state["volumes"][option("--resources")]["tag"] = option("--tags").rsplit("Value=", 1)[1]
elif op == "ec2 create-snapshot":
    out = "snap-1"
    state["log"].append("snapshot")
elif op == "ec2 describe-snapshots":
    out = "completed"
elif op == "ssm start-session":
    encoded = re.search(r"echo (\\S+) \\| base64", option("--parameters"))[1]
    script = base64.b64decode(encoded).decode()
    step = next((name for name in ("restore_marker.py", "echo installed", "quiesce.sh", "setup.sh", "umount") if name in script), script)
    state["log"].append(f"host {step}")
    if step == "restore_marker.py":
        out = "SHA " + "b" * 64 + "\\nADMIN admin@example.test\\n"
    if step == "echo installed":
        out = "installed\\n"
    out += "DEERFLOW_RC=" + ("1" if step == os.environ.get("FAIL_STEP") else "0")
elif op.split()[1] in ("describe-vpcs", "describe-subnets", "describe-instances", "get-parameter"):
    out = "x"
elif args[1] != "wait":
    sys.exit(f"unexpected call: {args}")
path.write_text(json.dumps(state))
if out:
    print(out)
sys.exit(code)
"""


@pytest.fixture
def deploy(tmp_path):
    scripts = tmp_path / "scripts"
    shutil.copytree(AWS, scripts, ignore=shutil.ignore_patterns("site.env", "__pycache__"))
    (tmp_path / "fake_aws.py").write_text(FAKE_AWS, encoding="utf-8")
    _stub(tmp_path, "aws", f'exec "{sys.executable}" "{tmp_path / "fake_aws.py"}" "$@"')
    state = tmp_path / "state.json"
    env = {**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}", "FAKE_STATE": str(state), "REPO_URL": "https://example.test/repo.git", "REF": "a" * 40, "STACK": "deerflow"}

    def run(*arguments, script="deploy.sh", **extra):
        result = subprocess.run(["bash", str(scripts / script), *arguments], env={**env, "HOME": str(tmp_path), **extra}, capture_output=True, text=True, timeout=120)
        saved = json.loads(state.read_text())
        log, saved["log"] = saved["log"], []
        state.write_text(json.dumps(saved))
        return result, log, saved["volumes"]

    return run


@posix
def test_deploy_creates_once_and_closes_the_site_before_an_update(deploy):
    result, log, volumes = deploy()
    assert result.returncode == 0, result.stderr
    assert log == ["create-stack", "create-volume vol-1 empty", "attach-volume vol-1", "host setup.sh"]

    result, log, volumes = deploy()
    assert result.returncode == 0, result.stderr
    assert log == ["update-stack", "host echo installed", "host quiesce.sh", "snapshot", "host setup.sh"]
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
    assert volumes["vol-1"] == {"tag": "replaced-deerflow", "instance": None}
    assert volumes["vol-2"] == {"tag": "deerflow", "instance": "i-1"}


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


@posix
def test_host_checks_run_while_the_site_is_closed(deploy):
    deploy()
    result, log, _ = deploy("host", script="accept.sh")
    assert result.returncode == 0, result.stderr
    checks = "host bash /opt/deer-flow/deploy/aws/host/checks.sh"
    assert log == [f"{checks} chat", f"{checks} sandbox", f"{checks} guard"]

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
    assert log == ["start-instances", "host bash /opt/deer-flow/deploy/aws/host/checks.sh resume"]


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
