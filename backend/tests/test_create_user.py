"""`python -m app.gateway.auth.create_user`, used where self-registration is closed."""

import asyncio
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from app.gateway.auth import create_user
from app.gateway.auth.config import AuthConfig, set_auth_config
from deerflow.config.app_config import reset_app_config

_SECRET = "test-secret-key-create-user-tests-min-32-chars"
_BACKEND = Path(__file__).resolve().parents[1]


def _write_config(tmp_path, local: dict) -> None:
    config = {
        "database": {"backend": "sqlite", "sqlite_dir": str(tmp_path / "db")},
        "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"},
        "auth": {"local": local},
    }
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")


@pytest.fixture
def site(tmp_path, monkeypatch):
    monkeypatch.setenv("DEER_FLOW_CONFIG_PATH", str(tmp_path / "config.yaml"))
    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path / "home"))
    monkeypatch.setattr("deerflow.config.paths._paths", None)
    reset_app_config()
    yield tmp_path
    reset_app_config()


def _command(email: str) -> subprocess.CompletedProcess:
    environment = {**os.environ, "PYTHONPATH": str(_BACKEND)}
    return subprocess.run([sys.executable, "-m", "app.gateway.auth.create_user", "--email", email], cwd=_BACKEND, env=environment, capture_output=True, text=True, timeout=120)


def _login(app, email: str, password: str):
    client = TestClient(app)
    return client, client.post("/api/v1/auth/login/local", data={"username": email, "password": password})


def test_with_registration_closed_the_operator_adds_users(site):
    from app.gateway import deps
    from app.gateway.app import create_app
    from app.gateway.routers.auth import _SETUP_STATUS_CACHE
    from deerflow.config import get_app_config
    from deerflow.persistence.engine import close_engine, init_engine_from_config

    _write_config(site, {"allow_registration": False, "allowed_email_domains": ["corp.example"]})
    set_auth_config(AuthConfig(jwt_secret=_SECRET))
    deps._cached_local_provider = deps._cached_repo = None
    _SETUP_STATUS_CACHE.clear()
    admin = {"email": "admin@example.com", "password": "Str0ng!Pass99"}
    asyncio.run(init_engine_from_config(get_app_config().database))
    try:
        app = create_app()
        # First-admin setup on an empty database, then registration is refused.
        assert TestClient(app).post("/api/v1/auth/initialize", json=admin).status_code == 201
        refused = TestClient(app).post("/api/v1/auth/register", json={"email": "new@corp.example", "password": "Str0ng!Pass99"})
        assert (refused.status_code, refused.json()["detail"]["code"]) == (403, "registration_disabled")
        assert _login(app, **admin)[1].status_code == 200

        added = _command("Colleague@Corp.Example")
        assert added.returncode == 0, added.stderr
        [credentials] = (site / "home").glob("user_initial_credentials_*.txt")
        assert stat.S_IMODE(credentials.stat().st_mode) == 0o600
        values = dict(line.split(": ", 1) for line in credentials.read_text(encoding="utf-8").splitlines() if ": " in line and not line.startswith("#"))
        assert values["password"] not in added.stdout + added.stderr

        client, first = _login(app, values["email"], values["password"])
        assert first.status_code == 200 and first.json()["needs_setup"] is True
        assert client.get("/api/v1/auth/me").json()["system_role"] == "user"
        # Nothing else works on the temporary password.
        blocked = client.get("/api/models")
        assert (blocked.status_code, blocked.json()["detail"]["code"]) == (403, "setup_required")

        def change(new_password: str, new_email: str | None):
            body = {"current_password": values["password"], "new_password": new_password, "new_email": new_email}
            return client.post("/api/v1/auth/change-password", json=body, headers={"X-CSRF-Token": client.cookies["csrf_token"]})

        assert change(values["password"], values["email"]).status_code == 400
        assert change("An0ther!Pass99", None).status_code == 400
        moved = change("An0ther!Pass99", "colleague@example.com")
        assert (moved.status_code, moved.json()["detail"]["code"]) == (400, "email_domain_not_allowed")
        assert client.get("/api/v1/auth/me").json()["needs_setup"] is True
        changed = change("An0ther!Pass99", values["email"])
        assert changed.status_code == 200, changed.text
        assert client.get("/api/models").status_code == 200
        assert _login(app, values["email"], values["password"])[1].status_code == 401

        again = _command("colleague@corp.example")
        assert again.returncode == 1 and "already exists" in again.stderr
        assert list((site / "home").glob("user_initial_credentials_*.txt")) == [credentials]
        kept = _login(app, values["email"], "An0ther!Pass99")[1]
        assert kept.status_code == 200 and kept.json()["needs_setup"] is False

        assert [_command(email).returncode for email in ("second@corp.example", "stranger@example.com", "third@corp.example")] == [0, 1, 0]
        files = (site / "home").glob("user_initial_credentials_*.txt")
        issued = [dict(line.split(": ", 1) for line in path.read_text(encoding="utf-8").splitlines() if line.startswith(("email: ", "password: "))) for path in files if path != credentials]
        assert sorted(entry["email"] for entry in issued) == ["second@corp.example", "third@corp.example"]
        assert [_login(app, entry["email"], entry["password"])[1].status_code for entry in issued] == [200, 200]
        assert _login(app, values["email"], "An0ther!Pass99")[1].status_code == 200
    finally:
        deps._cached_local_provider = deps._cached_repo = None
        _SETUP_STATUS_CACHE.clear()
        asyncio.run(close_engine())


@pytest.mark.parametrize(
    ("local", "email"),
    [
        ({"allowed_email_domains": ["corp.example"]}, "a@corp.example.evil.com"),
        ({"allowed_email_domains": ["corp.example"]}, "a@sub.corp.example"),
        ({"allowed_email_domains": ["corp.example"]}, "a@corp.test"),
        ({"allowed_email_domains": ["corp.example"]}, "a@corp.example@evil.com"),
        ({"allowed_email_domains": ["corp.example"]}, "corp.example"),
        ({"allowed_email_domains": []}, "a@corp.example"),
        ({}, "a@corp.example"),
    ],
)
def test_an_address_outside_the_configured_domains_adds_nothing(site, capsys, local, email):
    _write_config(site, local)
    assert asyncio.run(create_user._run(email)) == 1
    assert "Error:" in capsys.readouterr().err
    # Refused before the database or the credential file is touched.
    assert not (site / "db").exists() and not (site / "home").exists()
