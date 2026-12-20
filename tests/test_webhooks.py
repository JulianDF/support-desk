"""Inbound webhooks, outside demo mode, with a fake ticketing system."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from support_desk.config import load_settings
from support_desk.web.app import create_app
from tests.fakes import EXAMPLE_TEAM, FakeTicketing, FixedClock, map_ticketing_accounts

PAYLOAD = {
    "event": "created",
    "ticket": {
        "external_id": "SUP-1",
        "subject": "Cannot sign in",
        "body": "Our admin cannot sign in since this morning.",
        "customer_name": "Pat Example",
        "customer_email": "pat@example.test",
    },
}


@pytest.fixture
def app(tmp_path):
    settings = load_settings(
        {
            "SUPPORT_DESK_MODE": "live",
            "DATABASE_URL": "sqlite://",
            "SUPPORT_DESK_TEAM_FILE": str(EXAMPLE_TEAM),
            "SUPPORT_DESK_ADMIN_PASSWORD": "a-long-test-password",
            "SUPPORT_DESK_SECRET_KEY": "test-secret-key-of-at-least-32-characters",
            "SUPPORT_DESK_SECURE_COOKIES": "0",  # TestClient talks plain HTTP
            "SUPPORT_DESK_BRAND_DIR": str(tmp_path / "brand"),
        }
    )
    app = create_app(settings)
    app.state.desk.ticketing = FakeTicketing()
    app.state.desk.clock = FixedClock()
    return app


def post(client, payload=PAYLOAD, signature="good"):
    return client.post(
        "/webhooks/fake",
        content=json.dumps(payload).encode(),
        headers={"X-Test-Signature": signature, "Content-Type": "application/json"},
    )


def tickets(app):
    return app.state.desk.list_tickets()


def test_bad_signature_is_rejected(app):
    c = TestClient(app)
    r = post(c, signature="bad")
    assert r.status_code == 401
    assert tickets(app) == []


def test_good_signature_ingests_and_writes_back(app):
    map_ticketing_accounts(app.state.desk.team)  # without account ids there is nothing to write yet
    c = TestClient(app)
    r = post(c)
    assert r.status_code == 202 and r.json()["status"] == "accepted"
    [t] = tickets(app)
    assert t.external_id == "SUP-1" and t.owner
    # no model configured outside demo mode here: defaults, flagged for review
    assert t.needs_review and t.confidence is None and t.unsupported
    assert app.state.desk.ticketing.updates[0]["id"] == "SUP-1"


def test_duplicate_is_ignored(app):
    c = TestClient(app)
    post(c)
    r = post(c)
    assert r.status_code == 202 and r.json()["status"] == "duplicate"
    assert len(tickets(app)) == 1


def test_ignored_event_and_unknown_system(app):
    c = TestClient(app)
    r = post(c, {"event": "updated"})
    assert r.status_code == 202 and r.json()["status"] == "ignored"
    assert c.post("/webhooks/zendesk", content=b"{}").status_code == 404


def test_live_mode_needs_a_rep_account_to_act(app):
    c = TestClient(app)
    post(c)
    [t] = tickets(app)
    assert "Demo mode" not in c.get("/login").text
    login = c.post("/login", data={"username": "admin", "password": "a-long-test-password"})
    assert login.status_code == 200
    s = c.get("/api/state").json()
    assert s["mode"] == "live" and s["me"]["staff_id"] is None and "demo" not in s
    assert s["me"]["role"] == "admin" and s["me"]["can_switch_staff"] is False
    assert s["capabilities"]["ticketing"] == "fake" and s["capabilities"]["model"] is False
    r = c.post(f"/api/tickets/{t.id}/confirm-routing")
    assert r.status_code == 409 and "rep account" in r.json()["error"]
    assert c.post("/api/me", json={"staff_id": t.owner}).status_code == 409
    assert c.post("/api/demo/reset").status_code == 404
    r = c.post("/api/users", json={"username": "owner.rep", "password": "first-password-1", "staff_id": t.owner})
    assert r.status_code == 201
    c.post("/logout")
    c.post("/login", data={"username": "owner.rep", "password": "first-password-1"})
    assert c.post(
        "/api/account/password",
        json={"current_password": "first-password-1", "new_password": "second-password-2"},
    ).status_code == 200
    assert c.get("/api/state").json()["me"]["staff_id"] == t.owner
    assert c.post(f"/api/tickets/{t.id}/confirm-routing").status_code == 200
