"""The database remembers its mode: demo data and demo accounts never reach live mode."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from support_desk.config import ConfigError, load_settings
from support_desk.store import Store, UserRow
from support_desk.web.app import create_app
from support_desk.wiring import MODE_KEY
from tests.fakes import EXAMPLE_TEAM


def demo_env(tmp_path, db):
    return {
        "SUPPORT_DESK_MODE": "demo",
        "DATABASE_URL": db,
        "SUPPORT_DESK_DATA_DIR": str(tmp_path),
        "SUPPORT_DESK_BRAND_DIR": str(tmp_path / "brand"),
    }


def live_env(tmp_path, db):
    return {
        "SUPPORT_DESK_MODE": "live",
        "DATABASE_URL": db,
        "SUPPORT_DESK_DATA_DIR": str(tmp_path),
        "SUPPORT_DESK_BRAND_DIR": str(tmp_path / "brand"),
        "SUPPORT_DESK_ADMIN_PASSWORD": "a-strong-real-password",
        "SUPPORT_DESK_SECRET_KEY": "k" * 40,
        "SUPPORT_DESK_TEAM_FILE": str(EXAMPLE_TEAM),
    }


def recorded_mode(db):
    store = Store(db)
    try:
        with store.transaction() as tx:
            return tx.get_meta(MODE_KEY)
    finally:
        store.dispose()


@pytest.fixture
def db(tmp_path):
    return f"sqlite:///{tmp_path / 'shared.db'}"


def test_fresh_database_is_marked_with_the_mode(tmp_path):
    for mode, env in (("demo", demo_env), ("live", live_env)):
        db = f"sqlite:///{tmp_path / (mode + '.db')}"
        create_app(load_settings(env(tmp_path, db)))
        assert recorded_mode(db) == mode
        create_app(load_settings(env(tmp_path, db)))  # the same mode starts again


def test_demo_account_never_reaches_live_mode(tmp_path, db):
    """Port of the proof of concept: an admin made with the demo login, then live on the same DB."""
    c = TestClient(create_app(load_settings(demo_env(tmp_path, db))), base_url="http://testserver")
    c.post("/login", data={"username": "admin", "password": "admin"}, follow_redirects=False)
    r = c.post("/api/users", json={"username": "backdoor", "password": "backdoor-pass-123", "role": "admin"})
    assert r.status_code == 201

    with pytest.raises(ConfigError, match="set up by demo mode.*new, empty database"):
        create_app(load_settings(live_env(tmp_path, db)))


def test_demo_refuses_a_live_database(tmp_path, db):
    create_app(load_settings(live_env(tmp_path, db)))
    with pytest.raises(ConfigError, match="demo mode: this database was set up by live mode"):
        create_app(load_settings(demo_env(tmp_path, db)))


def _unmarked(db, *, other_setting=False, demo_trace=False, user=False):
    store = Store(db)
    store.create_all()
    with store.transaction() as tx:
        if demo_trace:
            tx.set_setting("demo.sample_index", 0)
        if user:
            tx.add_user(UserRow(
                username="rep", username_key="rep", password_hash="x", role="rep",
                created_at=datetime.now(UTC),
            ))
        if other_setting:
            tx.set_setting("unrelated", 1)
    store.dispose()


def test_unmarked_database_used_by_demo_is_refused_by_live(tmp_path, db):
    _unmarked(db, demo_trace=True)
    with pytest.raises(ConfigError, match="set up by demo mode"):
        create_app(load_settings(live_env(tmp_path, db)))
    assert recorded_mode(db) == "demo"


def test_unmarked_database_with_accounts_is_treated_as_live(tmp_path, db):
    _unmarked(db, user=True)
    with pytest.raises(ConfigError, match="set up by live mode"):
        create_app(load_settings(demo_env(tmp_path, db)))
    create_app(load_settings(live_env(tmp_path, db)))  # an existing live database keeps working
    assert recorded_mode(db) == "live"


def test_unmarked_empty_database_takes_the_current_mode(tmp_path, db):
    _unmarked(db, other_setting=True)  # settings alone are not data
    create_app(load_settings(live_env(tmp_path, db)))
    assert recorded_mode(db) == "live"
