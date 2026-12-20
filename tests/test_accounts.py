"""Per-rep accounts: hashing, account lifecycle, roles and sessions."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from support_desk.accounts import hash_password, verify_password
from support_desk.config import load_settings
from support_desk.web.app import create_app
from tests.fakes import EXAMPLE_TEAM, FakeTicketing, FixedClock

ADMIN_PASSWORD = "a-long-test-password"
FIRST = "first-password-1"
SECOND = "second-password-2"


@pytest.fixture
def live(tmp_path):
    settings = load_settings(
        {
            "SUPPORT_DESK_MODE": "live",
            "DATABASE_URL": "sqlite://",
            "SUPPORT_DESK_TEAM_FILE": str(EXAMPLE_TEAM),
            "SUPPORT_DESK_ADMIN_PASSWORD": ADMIN_PASSWORD,
            "SUPPORT_DESK_SECRET_KEY": "test-secret-key-of-at-least-32-characters",
            "SUPPORT_DESK_SECURE_COOKIES": "0",  # TestClient talks plain HTTP
            "SUPPORT_DESK_BRAND_DIR": str(tmp_path / "brand"),
        }
    )
    app = create_app(settings)
    app.state.desk.ticketing = FakeTicketing()
    app.state.desk.clock = FixedClock()
    return app


@pytest.fixture
def demo(tmp_path):
    settings = load_settings(
        {"SUPPORT_DESK_MODE": "demo", "DATABASE_URL": "sqlite://", "SUPPORT_DESK_BRAND_DIR": str(tmp_path / "brand")}
    )
    return create_app(settings)


def staff_ids(app) -> list[str]:
    return [s.id for s in app.state.desk.team.staff]


def login(app, user, password) -> TestClient:
    c = TestClient(app)
    r = c.post("/login", data={"username": user, "password": password}, follow_redirects=False)
    assert r.status_code == 303, r.text
    return c


def admin_of(app) -> TestClient:
    password = "admin" if app.state.desk.demo else ADMIN_PASSWORD
    return login(app, "admin", password)


def create(admin, username, staff_id, password=FIRST):
    return admin.post("/api/users", json={"username": username, "password": password, "staff_id": staff_id})


def rep_ready(app, admin, username, staff_id) -> TestClient:
    """Create a rep account, log in and complete the forced password change."""
    assert create(admin, username, staff_id).status_code == 201
    c = login(app, username, FIRST)
    r = c.post("/api/account/password", json={"current_password": FIRST, "new_password": SECOND})
    assert r.status_code == 200
    return c


# ------------------------------------------------------------------ hashing


def test_hash_round_trip_and_format():
    h = hash_password("correct horse battery")
    assert h.startswith("scrypt$16384$8$1$") and "correct" not in h
    assert verify_password("correct horse battery", h)
    assert not verify_password("correct horse batterY", h)
    assert hash_password("same password") != hash_password("same password")  # salted


@pytest.mark.parametrize("stored", ["", "plain", "md5$1$2$3$aa$bb", "scrypt$x$8$1$aa$bb", "scrypt$99999999$8$1$aa$bb"])
def test_malformed_hash_never_verifies(stored):
    assert verify_password("anything", stored) is False


# --------------------------------------------------------------- lifecycle


def test_account_lifecycle(live):
    admin = admin_of(live)
    a, b = staff_ids(live)[:2]
    r = create(admin, "Rep.One", a)
    assert r.status_code == 201
    user = r.json()
    assert user["staff_id"] == a and user["role"] == "rep" and user["active"] and user["must_change_password"]
    assert "password" not in json.dumps(user).replace("must_change_password", "")

    # user names are unique regardless of case; one active account per staff member
    assert create(admin, "rep.one", b).status_code == 409
    assert create(admin, "rep-two", a).status_code == 409
    assert create(admin, "ADMIN", b).status_code == 409
    assert create(admin, "rep-two", "nobody-here").status_code == 404
    assert create(admin, "rep-two", None).status_code == 422
    assert create(admin, "x", b).status_code == 422

    listed = admin.get("/api/users").json()
    assert [u["username"] for u in listed["users"]] == ["Rep.One"] and listed["admin_user"] == "admin"

    # first login: only the password change is allowed
    rep = login(live, "REP.ONE", FIRST)
    s = rep.get("/api/state").json()
    assert s["me"] == {
        "user": "Rep.One", "role": "rep", "staff_id": a, "can_switch_staff": False, "must_change_password": True,
    }
    assert "tickets" not in s and "team" not in s
    assert rep.get("/api/articles/anything").status_code == 403
    r = rep.post("/api/account/password", json={"current_password": "wrong-password", "new_password": SECOND})
    assert r.status_code == 403
    r = rep.post("/api/account/password", json={"current_password": FIRST, "new_password": FIRST})
    assert r.status_code == 422
    r = rep.post("/api/account/password", json={"current_password": FIRST, "new_password": SECOND})
    assert r.status_code == 200
    s = rep.get("/api/state").json()
    assert s["me"]["must_change_password"] is False and s["me"]["staff_id"] == a and "tickets" in s

    # later password change, with the current password
    r = rep.post("/api/account/password", json={"current_password": SECOND, "new_password": "third-password-3"})
    assert r.status_code == 200 and rep.get("/api/state").status_code == 200
    assert TestClient(live).post("/login", data={"username": "rep.one", "password": SECOND}).status_code == 401
    login(live, "rep.one", "third-password-3")

    # delete
    uid = user["id"]
    assert admin.delete(f"/api/users/{uid}").json() == {"deleted": uid}
    assert rep.get("/api/state").status_code == 401
    assert admin.delete(f"/api/users/{uid}").status_code == 404
    r = TestClient(live).post("/login", data={"username": "rep.one", "password": "third-password-3"})
    assert r.status_code == 401


def test_weak_passwords_rejected(live):
    admin = admin_of(live)
    a = staff_ids(live)[0]
    r = create(admin, "rep-one", a, password="short")
    assert r.status_code == 422 and "10" in r.json()["error"]
    assert create(admin, "rep-one", a, password=" " * 12).status_code == 422
    uid = create(admin, "rep-one", a).json()["id"]
    assert admin.post(f"/api/users/{uid}/password", json={"password": "123456789"}).status_code == 422
    rep = login(live, "rep-one", FIRST)
    r = rep.post("/api/account/password", json={"current_password": FIRST, "new_password": "tiny"})
    assert r.status_code == 422


def test_deactivated_and_reset_sessions_are_rejected(live):
    admin = admin_of(live)
    a = staff_ids(live)[0]
    rep = rep_ready(live, admin, "rep-one", a)
    uid = admin.get("/api/users").json()["users"][0]["id"]

    r = admin.post(f"/api/users/{uid}/active", json={"active": False})
    assert r.status_code == 200 and r.json()["active"] is False
    assert rep.get("/api/state").status_code == 401  # at the next request
    assert TestClient(live).post("/login", data={"username": "rep-one", "password": SECOND}).status_code == 401

    # while deactivated, the staff member can get a new account; reactivating the old one is then refused
    other = create(admin, "rep-one-new", a).json()["id"]
    assert admin.post(f"/api/users/{uid}/active", json={"active": True}).status_code == 409
    admin.delete(f"/api/users/{other}")
    assert admin.post(f"/api/users/{uid}/active", json={"active": True}).json()["active"] is True
    rep = login(live, "rep-one", SECOND)
    assert rep.get("/api/state").status_code == 200

    # an admin password reset ends the rep's sessions and forces a change
    r = admin.post(f"/api/users/{uid}/password", json={"password": "reset-password-9"})
    assert r.status_code == 200 and r.json()["must_change_password"] is True
    assert rep.get("/api/state").status_code == 401
    rep = login(live, "rep-one", "reset-password-9")
    assert rep.get("/api/state").json()["me"]["must_change_password"] is True


def test_session_rejected_when_staff_member_leaves_team_file(live):
    admin = admin_of(live)
    a = staff_ids(live)[0]
    rep = rep_ready(live, admin, "rep-one", a)
    live.state.accounts.staff_ids.discard(a)
    assert rep.get("/api/state").status_code == 401
    assert TestClient(live).post("/login", data={"username": "rep-one", "password": SECOND}).status_code == 401


# -------------------------------------------------------------------- roles


ADMIN_ROUTES = [
    ("GET", "/api/users", None),
    ("POST", "/api/users", {"username": "someone", "password": FIRST, "staff_id": "x"}),
    ("POST", "/api/users/1/password", {"password": FIRST}),
    ("POST", "/api/users/1/active", {"active": False}),
    ("DELETE", "/api/users/1", None),
    ("DELETE", "/api/brand", None),
]


@pytest.mark.parametrize("method, path, body", ADMIN_ROUTES)
def test_admin_routes_refuse_reps_and_anonymous(live, method, path, body):
    admin = admin_of(live)
    rep = rep_ready(live, admin, "rep-one", staff_ids(live)[0])
    kwargs = {"json": body} if body is not None else {}
    assert rep.request(method, path, **kwargs).status_code == 403
    assert TestClient(live).request(method, path, **kwargs).status_code == 401


def test_brand_upload_is_admin_only(live):
    admin = admin_of(live)
    rep = rep_ready(live, admin, "rep-one", staff_ids(live)[0])
    assert rep.post("/api/brand", data={"product_name": "Mine"}).status_code == 403
    assert admin.post("/api/brand", data={"product_name": "Ours"}).status_code == 200
    assert rep.get("/api/brand").json()["product_name"] == "Ours"


def test_admin_password_is_not_changed_in_the_app(live):
    admin = admin_of(live)
    r = admin.post(
        "/api/account/password", json={"current_password": ADMIN_PASSWORD, "new_password": "another-password"}
    )
    assert r.status_code == 409


def test_table_admin_account(live):
    admin = admin_of(live)
    r = admin.post("/api/users", json={"username": "second-admin", "password": FIRST, "role": "admin"})
    assert r.status_code == 201 and r.json()["staff_id"] is None
    r = admin.post(
        "/api/users",
        json={"username": "third-admin", "password": FIRST, "role": "admin", "staff_id": staff_ids(live)[0]},
    )
    assert r.status_code == 422
    r = admin.post("/api/users", json={"username": "boss", "password": FIRST, "role": "owner", "staff_id": None})
    assert r.status_code == 422
    other = login(live, "second-admin", FIRST)
    other.post("/api/account/password", json={"current_password": FIRST, "new_password": SECOND})
    assert other.get("/api/users").status_code == 200
    assert other.get("/api/state").json()["me"]["role"] == "admin"


def test_live_admin_cannot_change_tickets_but_rep_can(live):
    c = TestClient(live)
    payload = {
        "event": "created",
        "ticket": {"external_id": "SUP-9", "subject": "Cannot sign in", "body": "Our admin cannot sign in.",
                   "customer_name": "Pat Example", "customer_email": "pat@example.test"},
    }
    r = c.post("/webhooks/fake", content=json.dumps(payload).encode(),
               headers={"X-Test-Signature": "good", "Content-Type": "application/json"})
    assert r.status_code == 202
    admin = admin_of(live)
    t = admin.get("/api/state").json()["tickets"][0]
    for path in ("confirm-routing", "confirm-priority", "approve", "resolve", "regenerate"):
        r = admin.post(f"/api/tickets/{t['id']}/{path}")
        assert r.status_code == 409 and r.json()["error"] == "Log in with a rep account to work on tickets."
    r = admin.post(f"/api/tickets/{t['id']}/draft", json={"manual": "Hello"})
    assert r.status_code == 409
    owner = rep_ready(live, admin, "owner-rep", t["owner"])
    assert owner.post(f"/api/tickets/{t['id']}/confirm-routing").status_code == 200
    someone = next(s for s in staff_ids(live) if s != t["owner"])
    other = rep_ready(live, admin, "other-rep", someone)
    assert other.post(f"/api/tickets/{t['id']}/confirm-priority").status_code == 409


# --------------------------------------------------------------------- demo


def test_demo_admin_switches_and_rep_cannot(demo):
    admin = admin_of(demo)
    s = admin.get("/api/state").json()
    assert s["me"]["role"] == "admin" and s["me"]["can_switch_staff"] is True
    tickets = [t for t in s["tickets"] if t["status"] != "Resolved" and not t["pending"]]
    mine = tickets[0]
    other_staff = next(x for x in staff_ids(demo) if x != mine["owner"])
    assert admin.post("/api/me", json={"staff_id": other_staff}).status_code == 200
    assert admin.get("/api/state").json()["me"]["staff_id"] == other_staff
    assert admin.post("/api/me", json={"staff_id": mine["owner"]}).status_code == 200

    rep = rep_ready(demo, admin, "demo-rep", mine["owner"])
    s = rep.get("/api/state").json()
    assert s["me"]["staff_id"] == mine["owner"] and s["me"]["can_switch_staff"] is False
    assert rep.post("/api/me", json={"staff_id": other_staff}).status_code == 403
    assert rep.get("/api/state").json()["me"]["staff_id"] == mine["owner"]
    assert rep.post(f"/api/tickets/{mine['id']}/confirm-priority").status_code == 200
    theirs = next(t for t in tickets if t["owner"] != mine["owner"])
    assert rep.post(f"/api/tickets/{theirs['id']}/confirm-priority").status_code == 409
    assert rep.post("/api/brand", data={"product_name": "Mine"}).status_code == 403
    assert rep.get("/api/users").status_code == 403
    # demo reset keeps the accounts
    assert rep.post("/api/demo/reset").status_code == 200
    assert rep.get("/api/state").json()["me"]["staff_id"] == mine["owner"]


def test_failed_login_limit_is_per_user_name_and_address(demo):
    c = TestClient(demo)
    for _ in range(5):
        assert c.post("/login", data={"username": "someone", "password": "wrong-password"}).status_code == 401
    assert c.post("/login", data={"username": "someone", "password": "wrong-password"}).status_code == 429
    assert c.post("/login", data={"username": "admin", "password": "admin"}, follow_redirects=False).status_code == 303


def test_login_rotates_the_session(demo):
    c = TestClient(demo)
    c.post("/login", data={"username": "admin", "password": "admin"})
    first = c.cookies.get("support_desk_session")
    c.post("/login", data={"username": "admin", "password": "admin"})
    assert c.cookies.get("support_desk_session") != first
