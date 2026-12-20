"""Web security: login limits, session revocation, headers, cookie and key settings,
login timing, SVG sanitising and the public health check (red-team items M2, M4 and Lows)."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from itsdangerous import TimestampSigner
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from support_desk import accounts as accounts_mod
from support_desk.__main__ import server_options
from support_desk.config import ConfigError, load_settings
from support_desk.web import auth
from support_desk.web.app import create_app
from support_desk.web.auth import LoginLimiter
from support_desk.web.brand import css_unescape, sanitize_svg
from tests.fakes import EXAMPLE_TEAM, FakeTicketing, FixedClock

STATIC = Path(__file__).parent.parent / "support_desk" / "web" / "static"
ADMIN_PASSWORD = "a-long-test-password"
SECRET = "s" * 40
REP_PASSWORD = "rep-password-1"


def live_env(tmp_path, **extra) -> dict:
    return {
        "SUPPORT_DESK_MODE": "live",
        "DATABASE_URL": f"sqlite:///{tmp_path / 'desk.db'}",
        "SUPPORT_DESK_TEAM_FILE": str(EXAMPLE_TEAM),
        "SUPPORT_DESK_ADMIN_PASSWORD": ADMIN_PASSWORD,
        "SUPPORT_DESK_SECRET_KEY": SECRET,
        "SUPPORT_DESK_SECURE_COOKIES": "0",
        "SUPPORT_DESK_BRAND_DIR": str(tmp_path / "brand"),
        **extra,
    }


def make_live(tmp_path, **extra):
    app = create_app(load_settings(live_env(tmp_path, **extra)))
    app.state.desk.ticketing = FakeTicketing()
    app.state.desk.clock = FixedClock()
    return app


@pytest.fixture
def live(tmp_path):
    return make_live(tmp_path)


@pytest.fixture
def demo(tmp_path):
    settings = load_settings(
        {"SUPPORT_DESK_MODE": "demo", "DATABASE_URL": "sqlite://", "SUPPORT_DESK_BRAND_DIR": str(tmp_path / "brand")}
    )
    return create_app(settings)


def login(app, user="admin", password=ADMIN_PASSWORD, **client_kw) -> TestClient:
    c = TestClient(app, **client_kw)
    r = c.post("/login", data={"username": user, "password": password}, follow_redirects=False)
    assert r.status_code == 303, r.text
    return c


def with_cookie(app, cookie: str) -> TestClient:
    c = TestClient(app)
    c.cookies.set("support_desk_session", cookie)
    return c


def add_rep(app, username="rep-one") -> None:
    """A rep account that has already changed its first password."""
    staff_id = app.state.desk.team.staff[0].id
    created = app.state.accounts.create(username, "first-password-1", staff_id)
    app.state.accounts.change_own_password(created["id"], "first-password-1", REP_PASSWORD)


# ------------------------------------------------------------ M2: parallel guesses


def test_limiter_reserves_attempts_under_concurrency():
    limiter = LoginLimiter()
    barrier = threading.Barrier(60)

    def attempt(_):
        barrier.wait()
        return limiter.reserve("victim", "198.51.100.7")

    with ThreadPoolExecutor(60) as ex:
        results = list(ex.map(attempt, range(60)))
    assert sum(r is not None for r in results) == auth.MAX_FAILURES


def test_parallel_login_guesses_get_at_most_five_password_checks(live, monkeypatch):
    add_rep(live, "victim-rep")
    accounts = live.state.accounts
    real = accounts.authenticate
    calls = []
    lock = threading.Lock()

    def counting(username, password):
        with lock:
            calls.append(username)
        time.sleep(0.05)  # widen the window in which parallel requests overlap
        return real(username, password)

    monkeypatch.setattr(accounts, "authenticate", counting)

    def attempt(i):
        return TestClient(live).post("/login", data={"username": "victim-rep", "password": f"guess-{i}"}).status_code

    with ThreadPoolExecutor(30) as ex:
        codes = list(ex.map(attempt, range(30)))
    assert len(calls) <= auth.MAX_FAILURES
    assert codes.count(401) == len(calls) and codes.count(429) == 30 - len(calls)


def test_a_correct_login_takes_back_its_reservation():
    limiter = LoginLimiter()
    for _ in range(4):
        assert limiter.reserve("pat", "a") is not None
    ok = limiter.reserve("pat", "a")
    limiter.succeeded(ok)
    assert len(limiter.failures["@address:a"]) == 4  # the successful attempt is not a failure
    for _ in range(5):
        assert limiter.reserve("pat", "a") is not None  # the user name's failures were cleared
    assert limiter.reserve("pat", "a") is None


# ------------------------------------------------------- M4: shared address, proxies


def test_per_address_limit_slows_down_instead_of_locking_out():
    limiter = LoginLimiter()
    assert limiter.address_delay(0) == 0 and limiter.address_delay(19) == 0
    assert limiter.address_delay(20) == auth.ADDRESS_DELAY_STEP
    assert limiter.address_delay(21) == 2 * auth.ADDRESS_DELAY_STEP
    assert limiter.address_delay(10_000) == auth.MAX_ADDRESS_DELAY
    for i in range(500):
        limiter.reserve(f"junk-{i}", "proxy")
    attempt = limiter.reserve("admin", "proxy")
    assert attempt is not None and attempt.delay == auth.MAX_ADDRESS_DELAY


def test_junk_logins_from_one_address_do_not_lock_out_the_admin(live, monkeypatch):
    slept = []

    async def no_wait(seconds):
        slept.append(seconds)

    monkeypatch.setattr(auth.asyncio, "sleep", no_wait)
    c = TestClient(live)
    for i in range(40):
        assert c.post("/login", data={"username": f"nobody{i}", "password": "x"}).status_code == 401
    r = c.post("/login", data={"username": "admin", "password": ADMIN_PASSWORD}, follow_redirects=False)
    assert r.status_code == 303
    assert slept and max(slept) <= auth.MAX_ADDRESS_DELAY  # slowed down, not refused


def test_trusted_proxy_addresses_reach_the_limiter(live):
    # Behind a trusted proxy each client has its own address: five failures for the
    # admin from one client do not block the admin from another.
    wrapped = ProxyHeadersMiddleware(live, trusted_hosts="testclient")
    c = TestClient(wrapped)
    for _ in range(5):
        r = c.post(
            "/login", data={"username": "admin", "password": "wrong"}, headers={"X-Forwarded-For": "203.0.113.9"}
        )
        assert r.status_code == 401
    r = c.post("/login", data={"username": "admin", "password": "x"}, headers={"X-Forwarded-For": "203.0.113.9"})
    assert r.status_code == 429
    r = c.post(
        "/login",
        data={"username": "admin", "password": ADMIN_PASSWORD},
        headers={"X-Forwarded-For": "198.51.100.20"},
        follow_redirects=False,
    )
    assert r.status_code == 303


def test_trusted_proxies_setting(tmp_path):
    s = load_settings(live_env(tmp_path))
    assert s.trusted_proxies == "127.0.0.1,::1"
    assert server_options(s)["forwarded_allow_ips"] == "127.0.0.1,::1" and server_options(s)["proxy_headers"]
    s = load_settings(live_env(tmp_path, SUPPORT_DESK_TRUSTED_PROXIES=" 172.18.0.1, 10.1.2.3/16 "))
    assert s.trusted_proxies == "172.18.0.1,10.1.0.0/16"
    assert server_options(s)["forwarded_allow_ips"] == "172.18.0.1,10.1.0.0/16"
    for bad in ("*", "proxy.local", "10.0.0.0/99"):
        with pytest.raises(ConfigError, match="SUPPORT_DESK_TRUSTED_PROXIES"):
            load_settings(live_env(tmp_path, SUPPORT_DESK_TRUSTED_PROXIES=bad))


# ------------------------------------------------------------ session revocation


def test_logout_ends_the_session_on_the_server(live):
    c = login(live)
    stolen = c.cookies.get("support_desk_session")
    assert c.post("/logout", follow_redirects=False).status_code == 303
    assert with_cookie(live, stolen).get("/api/users").status_code == 401
    # a new login works again
    assert login(live).get("/api/users").status_code == 200


def test_logout_survives_a_restart(tmp_path):
    first = make_live(tmp_path)
    c = login(first)
    stolen = c.cookies.get("support_desk_session")
    c.post("/logout")
    second = make_live(tmp_path)  # same database and secret key
    assert with_cookie(second, stolen).get("/api/users").status_code == 401


def test_logout_ends_a_rep_session(live):
    add_rep(live)
    c = login(live, "rep-one", REP_PASSWORD)
    stolen = c.cookies.get("support_desk_session")
    assert with_cookie(live, stolen).get("/api/state").status_code == 200
    c.post("/logout")
    assert with_cookie(live, stolen).get("/api/state").status_code == 401
    assert login(live, "rep-one", REP_PASSWORD).get("/api/state").status_code == 200


def test_rotating_the_admin_password_ends_admin_sessions(tmp_path):
    first = make_live(tmp_path)
    cookie = login(first).cookies.get("support_desk_session")
    assert with_cookie(make_live(tmp_path), cookie).get("/api/users").status_code == 200  # same password: kept
    rotated = make_live(tmp_path, SUPPORT_DESK_ADMIN_PASSWORD="rotated-new-password")
    assert with_cookie(rotated, cookie).get("/api/users").status_code == 401


def test_admin_cookie_reveals_nothing_about_the_password(live):
    cookie = login(live).cookies.get("support_desk_session")
    data = json.loads(base64.b64decode(cookie.split(".")[0] + "=="))
    assert ADMIN_PASSWORD not in json.dumps(data)
    assert data["fp"] != hashlib.sha256(ADMIN_PASSWORD.encode()).hexdigest()[: len(data["fp"])]


def test_sessions_have_an_absolute_lifetime(live, monkeypatch):
    c = login(live)
    assert c.get("/api/users").status_code == 200
    later = time.time() + live.state.settings.session_max_age + 60
    monotonic = time.monotonic

    class Later:
        @staticmethod
        def time():
            return later

        @staticmethod
        def monotonic():
            return monotonic()

    monkeypatch.setattr(auth, "time", Later)
    assert c.get("/api/users").status_code == 401


def test_session_without_start_time_is_refused(live):
    forged = {"kind": "env", "user": "admin", "fp": auth.admin_fingerprint(live.state.settings, ADMIN_PASSWORD)}
    data = base64.b64encode(json.dumps(forged).encode())
    cookie = TimestampSigner(SECRET).sign(data).decode()
    assert with_cookie(live, cookie).get("/api/users").status_code == 401


# ---------------------------------------------------------------- security headers


def test_security_headers_on_pages_and_api(demo):
    anon = TestClient(demo)
    page = anon.get("/login")
    c = login(demo, password="admin")
    for r in (page, c.get("/"), c.get("/api/state"), c.get("/app.js"), anon.get("/healthz")):
        csp = r.headers["content-security-policy"]
        assert "default-src 'self'" in csp and "frame-ancestors 'none'" in csp and "object-src 'none'" in csp
        assert "base-uri 'none'" in csp and "form-action 'self'" in csp
        script = re.search(r"script-src ([^;]*)", csp).group(1)
        assert script.strip() == "'self'"  # no inline script, no eval
        assert r.headers["x-content-type-options"] == "nosniff"
        assert r.headers["x-frame-options"] == "DENY"
        # same-origin, not no-referrer: with no-referrer browsers send "Origin: null" on
        # same-origin form posts, which the same-origin check would refuse.
        assert r.headers["referrer-policy"] == "same-origin"
    assert c.get("/api/state").headers["cache-control"] == "no-store"
    assert page.headers["cache-control"] == "no-store"
    assert "strict-transport-security" not in page.headers  # plain HTTP demo


def test_login_page_style_carries_the_csp_nonce(demo):
    r = TestClient(demo).get("/login")
    nonce = re.search(r"'nonce-([^']+)'", r.headers["content-security-policy"]).group(1)
    styles = re.findall(r"<style([^>]*)>", r.text)
    assert styles and all(f'nonce="{nonce}"' in attrs for attrs in styles)
    assert "<script" not in r.text and not re.search(r"\son[a-z]+\s*=", r.text)
    assert TestClient(demo).get("/login").headers["content-security-policy"] != r.headers["content-security-policy"]


def test_front_end_has_nothing_the_csp_would_block(demo):
    """Static check of what the CSP blocks: inline script, event handler attributes,
    javascript: URLs, eval, and style elements without a nonce."""
    c = login(demo, password="admin")
    html = c.get("/").text
    for tag in re.findall(r"<script\b[^>]*>", html):
        assert "src=" in tag, tag
    assert not re.findall(r"<script\b[^>]*>\s*[^<\s]", html)  # no inline script body
    assert "<style" not in html
    for name in ("app.js", "lib.js"):
        js = (STATIC / name).read_text(encoding="utf-8")
        assert not re.search(r"""<[a-z][^>]*\son[a-z]+\s*=""", js, re.I), name
        assert "javascript:" not in js and "eval(" not in js and "new Function" not in js, name
        assert "<script" not in js and "<style" not in js, name
        assert not re.search(r"\.on[a-z]+\s*=\s*['\"`]", js), name  # handler from a string
    for asset in re.findall(r'(?:src|href)="([^"]+)"', html):
        assert asset.startswith(("data:", "/")) or not re.match(r"[a-z]+:", asset), asset


def test_hsts_only_with_secure_cookies(tmp_path):
    app = make_live(tmp_path, SUPPORT_DESK_SECURE_COOKIES="")
    r = TestClient(app, base_url="https://testserver").get("/login")
    assert r.headers["strict-transport-security"].startswith("max-age=")


# ------------------------------------------------------ secret key and Secure cookies


def test_live_mode_needs_a_long_secret_key(tmp_path):
    with pytest.raises(ConfigError, match="at least 32 characters"):
        load_settings(live_env(tmp_path, SUPPORT_DESK_SECRET_KEY="a"))
    with pytest.raises(ConfigError, match="at least 32 characters"):
        load_settings(live_env(tmp_path, SUPPORT_DESK_SECRET_KEY="x" * 31))
    assert load_settings(live_env(tmp_path, SUPPORT_DESK_SECRET_KEY="x" * 32)).secret_key == "x" * 32


def test_secure_cookies_default_on_in_live_mode(tmp_path):
    assert load_settings(live_env(tmp_path, SUPPORT_DESK_SECURE_COOKIES="")).secure_cookies is True
    assert load_settings(live_env(tmp_path, SUPPORT_DESK_SECURE_COOKIES="1")).secure_cookies is True
    for off in ("0", "false", "no", "OFF"):
        assert load_settings(live_env(tmp_path, SUPPORT_DESK_SECURE_COOKIES=off)).secure_cookies is False
    assert load_settings({"SUPPORT_DESK_MODE": "demo"}).secure_cookies is False
    assert load_settings({"SUPPORT_DESK_MODE": "demo", "SUPPORT_DESK_SECURE_COOKIES": "1"}).secure_cookies
    with pytest.raises(ConfigError, match="SUPPORT_DESK_SECURE_COOKIES"):
        load_settings(live_env(tmp_path, SUPPORT_DESK_SECURE_COOKIES="maybe"))


def test_live_cookie_is_secure_by_default(tmp_path):
    app = make_live(tmp_path, SUPPORT_DESK_SECURE_COOKIES="")
    c = TestClient(app, base_url="https://testserver")
    r = c.post("/login", data={"username": "admin", "password": ADMIN_PASSWORD}, follow_redirects=False)
    assert r.status_code == 303 and "secure" in r.headers["set-cookie"].lower()
    assert c.get("/api/users").status_code == 200


# ------------------------------------------------------------------ login timing


def test_every_login_branch_runs_one_password_hash(live, monkeypatch):
    add_rep(live)
    real = hashlib.scrypt
    accounts_mod.burn_time("")  # the dummy hash exists already in a running server
    runs = []

    def counting(*a, **kw):
        runs.append(1)
        return real(*a, **kw)

    monkeypatch.setattr(accounts_mod.hashlib, "scrypt", counting)
    cases = [
        ("admin", "wrong"),
        ("ADMIN", ADMIN_PASSWORD),
        ("nobody", "wrong"),
        ("rep-one", "wrong"),
        ("rep-one", REP_PASSWORD),
    ]
    for user, password in cases:
        runs.clear()
        TestClient(live).post("/login", data={"username": user, "password": password})
        assert len(runs) == 1, (user, password, len(runs))


# ---------------------------------------------------------------- SVG sanitiser

SVG = '<svg xmlns="http://www.w3.org/2000/svg">{}</svg>'


@pytest.mark.parametrize(
    "body",
    [
        '<style>@\\69mport "https://evil.example/x.css";</style>',
        '<rect style="fill:\\75rl(https://evil.example/t.png)"/>',
        "<style>rect{background:u\\rl(https://evil.example/a)}</style><rect/>",
        "<rect style=\"background:image-set('https://evil.example/x' 1x)\"/>",
        '<rect fill="\\75rl(https://evil.example/t.png)"/>',
        '<rect fill="u\\72l(https://evil.example/t.png)"/>',
        '<rect filter="url(https://evil.example/f.svg#a)"/>',
        "<rect fill=\"image-set('https://evil.example/x' 1x)\"/>",
        '<rect fill="u/**/rl(https://evil.example/x)"/>',
        '<rect style="fill:red;background:url(//evil.example/b)"/>',
    ],
)
def test_svg_external_references_are_removed(body):
    out = sanitize_svg(SVG.format(body).encode()).decode()
    assert "evil.example" not in out and "<style" not in out and "style=" not in out


def test_svg_keeps_plain_presentation_and_fragment_references():
    body = (
        '<defs><linearGradient id="g"><stop offset="0" stop-color="#fff"/></linearGradient></defs>'
        '<rect fill="url(#g)" style="stroke:#123456;stroke-width:2;opacity:.5;'
        "font-family:'Open Sans', sans-serif;fill:rgb(1, 2, 3)\"/>"
    )
    out = sanitize_svg(SVG.format(body).encode()).decode()
    assert 'stroke="#123456"' in out and 'stroke-width="2"' in out and 'opacity=".5"' in out
    assert 'fill="rgb(1, 2, 3)"' in out  # the style declaration wins, as in CSS
    assert "Open Sans" in out and 'stop-color="#fff"' in out


def test_css_unescape():
    assert css_unescape("\\75rl(") == "url("
    assert css_unescape("\\000075 rl(") == "url("
    assert css_unescape("u\\rl") == "url"
    assert css_unescape("@\\69mport") == "@import"
    assert css_unescape("a/* x */b") == "ab"


# ---------------------------------------------------------------- health check


def test_public_health_check_is_bare_and_details_need_the_admin(live):
    assert TestClient(live).get("/healthz").json() == {"status": "ok"}
    assert TestClient(live).get("/api/health").status_code == 401
    details = login(live).get("/api/health").json()
    assert details == {"status": "ok", "mode": "live", "intake": {"pending": 0, "failed": 0}}
    add_rep(live)
    assert login(live, "rep-one", REP_PASSWORD).get("/api/health").status_code == 403
