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
    "SUPPORT_DESK_SECRET_KEY": "test-secret",
    "SUPPORT_DESK_TEAM_FILE": str(EXAMPLE_TEAM),
    "DATABASE_URL": "sqlite://",
}


def test_demo_detection():
    assert is_demo({}) is True
    assert is_demo({"SUPPORT_DESK_MODE": "demo", "JIRA_BASE_URL": "https://x"}) is True
    assert is_demo({"JIRA_BASE_URL": "https://x"}) is False
    assert is_demo({"SUPPORT_DESK_MODE": "live"}) is False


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
