"""HTTP API in demo mode (SQLite in memory), including the mock's walkthrough."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from support_desk.config import load_settings
from support_desk.web.app import create_app

FIELDS = {
    "inquiry": "Technical support",
    "skill": "API & webhooks",
    "language": "English",
    "tier": "Enterprise",
}


@pytest.fixture
def anon(tmp_path):
    settings = load_settings(
        {
            "SUPPORT_DESK_MODE": "demo",
            "DATABASE_URL": "sqlite://",
            "SUPPORT_DESK_BRAND_DIR": str(tmp_path / "brand"),
        }
    )
    return TestClient(create_app(settings))


@pytest.fixture
def client(anon):
    r = anon.post("/login", data={"username": "admin", "password": "admin"}, follow_redirects=False)
    assert r.status_code == 303
    return anon


def ticket(client, tid):
    return next(t for t in client.get("/api/state").json()["tickets"] if t["id"] == tid)


def as_(client, staff_id):
    assert client.post("/api/me", json={"staff_id": staff_id}).status_code == 200


def test_login_required(anon):
    assert anon.get("/api/state").status_code == 401
    assert anon.get("/api/state").json() == {"error": "Log in first."}
    r = anon.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"
    assert anon.post("/api/tickets/NF-2048/approve").status_code == 401
    assert anon.get("/healthz").json() == {"status": "ok"}  # no mode or counts without a login
    assert anon.get("/api/health").status_code == 401
    page = anon.get("/login").text
    assert "admin" in page and "Demo mode" in page


def test_login_rejects_wrong_password_and_rate_limits(anon):
    for _ in range(5):
        assert anon.post("/login", data={"username": "admin", "password": "x"}).status_code == 401
    assert anon.post("/login", data={"username": "admin", "password": "admin"}).status_code == 429


def test_login_sets_httponly_session(anon):
    r = anon.post("/login", data={"username": "admin", "password": "admin"}, follow_redirects=False)
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie
    assert anon.get("/").status_code == 200


def test_state_shape(client):
    s = client.get("/api/state").json()
    assert set(s) >= {"mode", "now", "now_label", "me", "team", "tickets", "brand", "capabilities", "demo"}
    assert s["mode"] == "demo"
    assert s["now"].startswith("2026-10-15T14:24")
    assert s["me"]["staff_id"] == "rosa"  # first staff member who owns tickets
    assert s["capabilities"] == {"demo": True, "model": True, "ticketing": "demo", "crm": "demo-crm", "kb": "demo-kb"}
    assert len(s["tickets"]) == 10
    rosa = next(p for p in s["team"]["staff"] if p["id"] == "rosa")
    assert {"initials", "color", "role", "shift", "languages", "available", "load"} <= set(rosa)
    # Active workload leaves out Waiting tickets (shown separately): rosa has 4 Open and 1 Waiting.
    assert rosa["load"] == 4 and rosa["waiting"] == 1 and rosa["available"] is True
    assert "Technical support" in s["team"]["inquiry_types"]
    t = next(t for t in s["tickets"] if t["id"] == "NF-2037")
    assert t["deadline_minutes"] == -60 and t["sla_breached"] is True
    assert t["account"]["id"] and t["assigned_why"][0].startswith("Trusted account")
    assert t["history"][0]["type"] == "assigned"
    assert s["brand"]["product_name"] == "Support Desk"


def test_walkthrough_approve_prepared_reply(client):
    r = client.post("/api/tickets/NF-2048/approve")
    assert r.status_code == 200
    t = r.json()
    assert t["status"] == "Waiting" and t["approved"][0]["note_ref"].startswith("demo-note-")
    assert len(t["approved"][0]["sources"]) == 3
    log = client.get("/api/state").json()["demo"]["ticketing_log"]["NF-2048"]
    note = next(e for e in log if e["kind"] == "private_note")
    assert "Sources" in note["payload"]["text"] and "[1]" in note["payload"]["text"]


def test_walkthrough_specialist_handoff(client):
    r = client.post("/api/tickets/NF-2051/route-preview", json={"fields": FIELDS, "specialist": True})
    assert r.status_code == 200 and r.json()["person"]["id"] == "diego"
    r = client.post(
        "/api/tickets/NF-2051/handoff",
        json={"fields": FIELDS, "specialist": True, "note": "Webhook review"},
    )
    t = r.json()
    assert r.status_code == 200 and t["owner"] == "rosa" and t["pending"]["to_id"] == "diego"
    assert t["inquiry"] == "Customer support"
    # yuki is not the recipient
    as_(client, "yuki")
    assert client.post("/api/tickets/NF-2051/handoff/accept").status_code == 409
    as_(client, "diego")
    t = client.post("/api/tickets/NF-2051/handoff/accept").json()
    assert t["owner"] == "diego" and t["reassigned_by"] == "rosa" and t["pending"] is None
    assert (t["inquiry"], t["skill"]) == ("Technical support", "API & webhooks")
    first = next(p for p in client.get("/api/state").json()["team"]["staff"] if p["id"] == "diego")["first_name"]
    assert t["closing"].endswith(first)
    assert [e["type"] for e in t["history"]][-2:] == ["requested", "accepted"]
    s = client.get("/api/state").json()
    update = [e for e in s["demo"]["ticketing_log"]["NF-2051"] if e["kind"] == "update"][-1]
    assert update["payload"]["inquiry"] == "Technical support"


def test_walkthrough_manual_reply(client):
    r = client.post("/api/tickets/NF-2046/approve")
    assert r.status_code == 409 and "complete reply" in r.json()["error"]
    manual = "I am arranging a specialist review. Please keep the pipeline paused."
    t = client.post("/api/tickets/NF-2046/draft", json={"manual": manual}).json()
    assert t["manual"] == manual
    t = client.post("/api/tickets/NF-2046/approve").json()
    assert t["approved"][0]["body"] == manual and t["approved"][0]["sources"] == []


def test_edited_claim_blocks_approval_until_checked(client):
    t = client.post(
        "/api/tickets/NF-2039/draft", json={"blocks": [{"index": 0, "text": "Resend it from Members."}]}
    ).json()
    assert t["draft"][0]["needs_recheck"] is True
    r = client.post("/api/tickets/NF-2039/approve")
    assert r.status_code == 409 and "Recheck" in r.json()["error"]
    t = client.post("/api/tickets/NF-2039/draft/0/recheck").json()
    assert t["draft"][0]["recheck_note"] and t["draft"][0]["needs_recheck"] is True
    assert client.post("/api/tickets/NF-2039/approve").status_code == 409
    client.post("/api/tickets/NF-2039/draft/0/checked")
    assert client.post("/api/tickets/NF-2039/approve").status_code == 200


def test_non_owner_gets_409(client):
    as_(client, "yuki")
    r = client.post("/api/tickets/NF-2048/approve")
    assert r.status_code == 409 and r.json() == {"error": "Only the assigned representative can approve."}
    r = client.post("/api/tickets/NF-2048/handoff", json={"fields": FIELDS, "specialist": True})
    assert r.status_code == 409 and "current owner" in r.json()["error"]


def test_unknown_ticket_and_staff(client):
    assert client.post("/api/tickets/NOPE/approve").status_code == 404
    assert client.post("/api/me", json={"staff_id": "nobody"}).status_code == 404


def test_priority_change_keeps_breach(client):
    as_(client, "ben")
    t = client.post("/api/tickets/NF-2037/priority", json={"priority": "P2"}).json()
    assert t["deadline_minutes"] == 120 and t["sla_breached"] is True
    assert client.post("/api/tickets/NF-2037/priority", json={"priority": "P9"}).status_code == 409


def test_resolve_and_reopen(client):
    t = client.post("/api/tickets/NF-2048/resolve").json()
    assert t["status"] == "Resolved"
    assert client.post("/api/tickets/NF-2048/approve").status_code == 409
    assert client.post("/api/tickets/NF-2048/reopen").json()["status"] == "Open"


def test_article_lookup(client):
    a = client.get("/api/articles/KB-104").json()
    assert a["title"] and len(a["passages"]) == 3
    assert client.get("/api/articles/KB-000").status_code == 404


def test_cross_origin_post_refused(client):
    r = client.post("/api/tickets/NF-2048/approve", headers={"Origin": "https://evil.example"})
    assert r.status_code == 403
    r = client.post("/api/tickets/NF-2048/approve", headers={"Origin": "http://testserver"})
    assert r.status_code == 200


def test_demo_reset(client):
    client.post("/api/tickets/NF-2048/approve")
    as_(client, "yuki")
    r = client.post("/api/demo/reset")
    assert r.status_code == 200 and r.json()["seeded"] == 10
    s = client.get("/api/state").json()
    assert ticket(client, "NF-2048")["status"] == "Open"
    assert s["me"]["staff_id"] == "rosa" and s["demo"]["ticketing_log"] == {}


def test_simulate_ticket_through_pipeline(client):
    t = client.post("/api/demo/simulate-ticket").json()
    assert t["id"] == "NF-2052"
    assert t["owner"] and len(t["assigned_why"]) >= 3
    assert t["assigned_why"][0].startswith("Trusted account")
    assert t["assigned_why"][1].startswith("AI suggested")
    assert t["draft"] and all(b["article_id"] for b in t["draft"])
    assert t["history"][0]["type"] == "assigned"

    billing = client.post("/api/demo/simulate-ticket").json()
    assert billing["inquiry"] == "Billing" and billing["owner"] == "renata"
    assert "Trained billing specialist" in billing["assigned_why"]

    unsupported = client.post("/api/demo/simulate-ticket").json()
    assert unsupported["unsupported"] is True and unsupported["draft"] == []
    assert unsupported["account"]["source"] == "none"

    custom = client.post(
        "/api/demo/simulate-ticket",
        json={
            "subject": "Hola",
            "body": "Hola, gracias por favor ayuda con nuestro pipeline run.",
            "email": "x@y.example",
        },
    ).json()
    assert custom["language"] == "Spanish" and custom["owner"]
    assert len(client.get("/api/state").json()["tickets"]) == 14


def test_static_requires_login(anon):
    r = anon.get("/styles.css", follow_redirects=False)
    assert r.status_code == 303
    anon.post("/login", data={"username": "admin", "password": "admin"})
    client = anon
    assert client.get("/styles.css").status_code == 200
    assert client.get("/../pyproject.toml").status_code == 404


def test_demo_seeded_drafts_are_approvable_after_snapshots(client):
    """The authored demo drafts carry source copies and pass the support check."""
    s = client.get("/api/state").json()
    drafted = [t for t in s["tickets"] if t["draft"] and t["status"] != "Resolved"]
    assert drafted
    for t in drafted:
        for b in t["draft"]:
            assert b["snapshot"] and not b["needs_recheck"], (t["id"], b)
    for t in drafted:
        as_(client, t["owner"])
        r = client.post(f"/api/tickets/{t['id']}/approve")
        assert r.status_code == 200, (t["id"], r.json())
        log = client.get("/api/state").json()["demo"]["ticketing_log"][t["id"]]
        note = [e for e in log if e["kind"] == "private_note"][-1]
        assert "Approval reference: " in note["payload"]["text"]


def test_delete_paragraph_and_sign_off_check_endpoints(client):
    t = ticket(client, "NF-2048")
    as_(client, t["owner"])
    t = client.post("/api/tickets/NF-2048/draft/2/delete").json()
    assert len(t["draft"]) == 2 and t["history"][-1]["type"] == "deleted"
    t = client.post("/api/tickets/NF-2048/draft", json={"closing": "Best,\nAnna\nWe will refund 50 EUR."}).json()
    assert t["closing_check"]
    r = client.post("/api/tickets/NF-2048/approve")
    assert r.status_code == 409 and "sign-off" in r.json()["error"]
    t = client.post("/api/tickets/NF-2048/closing/checked").json()
    assert t["closing_check"] is None
    assert client.post("/api/tickets/NF-2048/approve").status_code == 200
