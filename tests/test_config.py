"""Start-up refusals outside demo mode, demo detection, and demo isolation."""

from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from support_desk.config import ConfigError, is_demo, load_settings
from tests.fakes import EXAMPLE_TEAM

ROOT = Path(__file__).parent.parent
GOOD = {
    "SUPPORT_DESK_MODE": "live",
    "SUPPORT_DESK_ADMIN_PASSWORD": "a-long-test-password",
    "SUPPORT_DESK_SECRET_KEY": "test-secret-key-of-at-least-32-characters",
    "SUPPORT_DESK_SECURE_COOKIES": "0",  # TestClient talks plain HTTP
    "SUPPORT_DESK_TEAM_FILE": str(EXAMPLE_TEAM),
    "DATABASE_URL": "sqlite://",
}


def test_demo_detection():
    assert is_demo({}) is True
    assert is_demo({"SUPPORT_DESK_MODE": "demo", "JIRA_BASE_URL": "https://x"}) is True
    assert is_demo({"SUPPORT_DESK_MODE": "live"}) is False
    assert is_demo({"SUPPORT_DESK_MODE": "  Live "}) is False
    assert is_demo({"SUPPORT_DESK_MODE": " DEMO"}) is True


@pytest.mark.parametrize("value", ["production", "prod", "true", "1", "demo-ish"])
def test_unknown_mode_refuses_to_start(value):
    with pytest.raises(ConfigError, match="must be 'demo' or 'live'"):
        load_settings({**GOOD, "SUPPORT_DESK_MODE": value})


@pytest.mark.parametrize(
    "name, value",
    [
        ("SUPPORT_DESK_ADMIN_PASSWORD", "my-strong-password"),
        ("SUPPORT_DESK_ADMIN_USER", "owner"),
        ("SUPPORT_DESK_SECRET_KEY", "s" * 40),
        ("SUPPORT_DESK_TEAM_FILE", str(EXAMPLE_TEAM)),
        ("SUPPORT_DESK_TICKETING", "jira"),
        ("SUPPORT_DESK_CRM", "hubspot"),
        ("JIRA_BASE_URL", "https://x.example"),
        ("JIRA_EMAIL", "a@example.test"),
        ("JIRA_API_TOKEN", "t"),
        ("JIRA_WEBHOOK_SECRET", "w"),
        ("HUBSPOT_ACCESS_TOKEN", "h"),
        ("DATABASE_URL", "postgresql://u:p@db:5432/desk"),
    ],
)
def test_unset_mode_with_a_live_setting_refuses_to_start(name, value):
    with pytest.raises(ConfigError, match=f"SUPPORT_DESK_MODE is not set.*{name}"):
        load_settings({name: value})


def test_unset_mode_with_nothing_configured_is_the_demo():
    # The keyless default, also with the database URL docker-compose.yml sets by default.
    compose_url = "postgresql://support_desk:support-desk-local-only@db:5432/support_desk"
    assert load_settings({}).demo is True
    assert load_settings({"DATABASE_URL": compose_url, "SUPPORT_DESK_DATA_DIR": "/data"}).demo


@pytest.mark.parametrize("name", ["SUPPORT_DESK_ADMIN_PASSWORD", "SUPPORT_DESK_ADMIN_USER"])
def test_demo_never_replaces_a_configured_admin_login(name):
    with pytest.raises(ConfigError, match="admin / admin"):
        load_settings({"SUPPORT_DESK_MODE": "demo", name: "configured"})


def test_live_settings_load():
    s = load_settings(GOOD)
    assert s.demo is False and s.admin_password == "a-long-test-password"


@pytest.mark.parametrize(
    "change, message",
    [
        ({"SUPPORT_DESK_ADMIN_PASSWORD": ""}, "SUPPORT_DESK_ADMIN_PASSWORD"),
        ({"SUPPORT_DESK_ADMIN_PASSWORD": "admin"}, "SUPPORT_DESK_ADMIN_PASSWORD"),
        ({"SUPPORT_DESK_SECRET_KEY": ""}, "SUPPORT_DESK_SECRET_KEY"),
        ({"SUPPORT_DESK_TEAM_FILE": ""}, "SUPPORT_DESK_TEAM_FILE"),
        ({"SUPPORT_DESK_TEAM_FILE": "/nonexistent/team.yaml"}, "Team file not found"),
    ],
)
def test_refuses_to_start_outside_demo(change, message):
    with pytest.raises(ConfigError, match=message):
        load_settings({**GOOD, **change})


def test_demo_uses_admin_admin_and_a_secret():
    s = load_settings({"SUPPORT_DESK_MODE": "demo"})
    assert (s.admin_user, s.admin_password) == ("admin", "admin") and s.secret_key


def test_postgres_url_uses_psycopg3():
    s = load_settings({**GOOD, "DATABASE_URL": "postgresql://u:p@db:5432/desk"})
    assert s.database_url == "postgresql+psycopg://u:p@db:5432/desk"


def test_demo_never_imported_outside_demo_mode(tmp_path):
    code = textwrap.dedent(
        f"""
        import sys
        from support_desk.config import load_settings
        from support_desk.web.app import create_app
        env = {GOOD!r}
        env["SUPPORT_DESK_BRAND_DIR"] = {str(tmp_path)!r}
        app = create_app(load_settings(env))
        from fastapi.testclient import TestClient
        c = TestClient(app)
        c.post("/login", data={{"username": "admin", "password": env["SUPPORT_DESK_ADMIN_PASSWORD"]}})
        assert c.get("/api/state").status_code == 200
        leaked = [m for m in sys.modules if m == "demo" or m.startswith("demo.")]
        assert not leaked, leaked
        print("ok")
        """
    )
    r = subprocess.run(
        [sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=60
    )
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip().endswith("ok")
