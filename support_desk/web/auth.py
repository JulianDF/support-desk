"""Login, sessions, roles and the same-origin check.

The admin account comes from the environment; rep accounts live in the users
table (support_desk.accounts). The session cookie is signed with the secret
key by Starlette's SessionMiddleware (httponly, samesite=lax, Secure in live
mode). Every request re-checks that the account still exists, is active and is
linked to a staff member in the team file, and that its password has not
changed since login (for the admin from the environment: a keyed fingerprint of
SUPPORT_DESK_ADMIN_PASSWORD, so rotating it ends admin sessions).

Sessions also end on the server: a session older than the session lifetime is
refused whatever the cookie says, and logging out records the time in the
database, which ends every session of that user started before it (on every
browser, and across restarts).

Login limits: at most MAX_FAILURES failed attempts per user name and address in
the window, counted before the password is checked so that parallel guesses
cannot pass the check together. Per address, whatever the user name, failures
beyond ADDRESS_FREE_FAILURES slow every further attempt down (up to
MAX_ADDRESS_DELAY seconds) instead of refusing it, so junk logins from a shared
address cannot lock other users out.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import secrets
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from urllib.parse import urlsplit

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.exc import IntegrityError
from starlette.concurrency import run_in_threadpool

from support_desk.accounts import Accounts, burn_time, fingerprint
from support_desk.web.security import content_security_policy


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


class NotLoggedIn(Exception):
    """Raised for page requests without a session; answered with a redirect."""


MAX_FAILURES = 5  # per user name and address: a hard limit
ADDRESS_FREE_FAILURES = 20  # per address, whatever the user name, before attempts slow down
ADDRESS_DELAY_STEP = 0.25  # seconds for the first attempt over the free failures, doubling
MAX_ADDRESS_DELAY = 5.0
WINDOW_SECONDS = 300
PRUNE_ABOVE = 10_000  # tracked keys before expired ones are dropped


@dataclass(frozen=True)
class Attempt:
    """A login attempt counted as failed until it succeeds."""

    name_key: str
    address_key: str
    stamp: float
    delay: float


class LoginLimiter:
    """In-process limits on failed logins, safe under concurrent requests.

    `reserve` counts the attempt as a failure under a lock before the password
    is checked; `succeeded` takes it back. So N parallel guesses for one user
    name from one address get at most MAX_FAILURES password checks.
    """

    def __init__(
        self,
        max_failures: int = MAX_FAILURES,
        window: float = WINDOW_SECONDS,
        address_free_failures: int = ADDRESS_FREE_FAILURES,
        delay_step: float = ADDRESS_DELAY_STEP,
        max_delay: float = MAX_ADDRESS_DELAY,
    ):
        self.max = max_failures
        self.address_free = address_free_failures
        self.delay_step = delay_step
        self.max_delay = max_delay
        self.window = window
        self.failures: dict[str, deque] = defaultdict(deque)
        self._lock = threading.Lock()

    def _trim(self, key: str, now: float) -> deque:
        q = self.failures[key]
        cutoff = now - self.window
        while q and q[0] < cutoff:
            q.popleft()
        return q

    def _prune(self, now: float) -> None:
        if len(self.failures) <= PRUNE_ABOVE:
            return
        for key in list(self.failures):
            if not self._trim(key, now):
                del self.failures[key]

    def address_delay(self, failures: int) -> float:
        """Seconds to wait for an attempt when the address already has this many failures."""
        excess = failures - self.address_free
        if excess < 0:
            return 0.0
        return min(self.max_delay, self.delay_step * 2 ** min(excess, 16))

    def reserve(self, username: str, address: str) -> Attempt | None:
        """Count an attempt before checking it; None when the user name is blocked for this address."""
        name_key = f"{username.strip().lower()}|{address}"
        address_key = "@address:" + address
        with self._lock:
            now = time.monotonic()
            self._prune(now)
            q = self._trim(name_key, now)
            if len(q) >= self.max:
                return None
            a = self._trim(address_key, now)
            delay = self.address_delay(len(a))
            q.append(now)
            a.append(now)
            return Attempt(name_key, address_key, now, delay)

    def succeeded(self, attempt: Attempt) -> None:
        """A correct login: forget this user name's failures from this address and the reservation."""
        with self._lock:
            self.failures.pop(attempt.name_key, None)
            a = self.failures.get(attempt.address_key)
            if a is not None:
                try:
                    a.remove(attempt.stamp)
                except ValueError:
                    pass

    def blocked(self, key: str) -> bool:
        with self._lock:
            return len(self._trim(key, time.monotonic())) >= self.max


@dataclass(frozen=True)
class Identity:
    user: str
    role: str  # "admin" or "rep"
    account_id: int | None  # None for the admin from the environment
    staff_id: str | None  # the linked staff member of a rep account
    must_change_password: bool = False

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"


_UNSET = object()


def identity(request: Request) -> Identity | None:
    """Who is logged in, re-checked against the account on every request."""
    cached = getattr(request.state, "identity", _UNSET)
    if cached is not _UNSET:
        return cached
    who = _resolve(request)
    if who is None and request.session:
        request.session.clear()
    request.state.identity = who
    return who


# ------------------------------------------------------------ session checks


def admin_fingerprint(settings, password: str) -> str:
    """A keyed fingerprint of an admin password, kept in the admin's session.

    Keyed with the secret key, so the readable (signed, not encrypted) cookie
    reveals nothing usable about the password.
    """
    key = settings.secret_key.encode()
    return hmac.new(key, b"admin-password\x00" + password.encode(), hashlib.sha256).hexdigest()[:32]


def _principal(session) -> str | None:
    kind = session.get("kind")
    if kind == "env":
        return "env"
    if kind == "account" and isinstance(session.get("uid"), int):
        return f"account:{session['uid']}"
    return None


def _ended_key(principal: str) -> str:
    return f"sessions-ended:{principal}"


def sessions_ended_at(request: Request, principal: str) -> float:
    """When this user last logged out (0 if never): sessions started before then are refused."""
    with request.app.state.desk.store.transaction() as tx:
        raw = tx.get_meta(_ended_key(principal))
    try:
        return float(raw) if raw else 0.0
    except ValueError:
        return 0.0


def end_sessions(request: Request, principal: str) -> None:
    """End every session of this user started up to now, on every browser."""
    for attempt in range(2):
        try:
            with request.app.state.desk.store.transaction() as tx:
                tx.set_meta(_ended_key(principal), repr(time.time()))
            return
        except IntegrityError:  # a parallel logout inserted the row first
            if attempt:
                raise


def _session_current(request: Request, principal: str) -> bool:
    started = request.session.get("iat")
    if not isinstance(started, (int, float)) or isinstance(started, bool):
        return False
    now = time.time()
    if now - started > request.app.state.settings.session_max_age:
        return False  # an absolute lifetime: the cookie is re-signed on every response
    return started > sessions_ended_at(request, principal)


def _resolve(request: Request) -> Identity | None:
    session = request.session
    kind = session.get("kind")
    principal = _principal(session)
    if principal is None:
        return None
    if kind == "env":
        settings = request.app.state.settings
        if session.get("user") != settings.admin_user:
            return None
        if not hmac.compare_digest(
            str(session.get("fp", "")), admin_fingerprint(settings, settings.admin_password)
        ):
            return None  # the admin password changed since this login
        if not _session_current(request, principal):
            return None
        return Identity(user=settings.admin_user, role="admin", account_id=None, staff_id=None)
    if kind == "account":
        accounts: Accounts = request.app.state.accounts
        uid = session.get("uid")
        if not _session_current(request, principal):
            return None
        row = accounts.session_user(uid, session.get("fp", ""))
        if row is None:
            return None
        return Identity(
            user=row.username,
            role=row.role,
            account_id=row.id,
            staff_id=row.staff_id if row.role == "rep" else None,
            must_change_password=row.must_change_password,
        )
    return None


def logged_in(request: Request) -> bool:
    return identity(request) is not None


# Paths a user who must change their password may still call.
PASSWORD_CHANGE_PATHS = {"/api/state", "/api/account/password"}


def require_session(request: Request) -> Identity:
    who = identity(request)
    if who is None:
        raise ApiError(401, "Log in first.")
    if who.must_change_password and request.url.path not in PASSWORD_CHANGE_PATHS:
        raise ApiError(403, "Change your password first.")
    return who


def require_admin(request: Request) -> Identity:
    who = require_session(request)
    if not who.is_admin:
        raise ApiError(403, "Only the admin can do this.")
    return who


def same_origin(request: Request) -> None:
    """Reject state changes whose Origin or Referer names another site.

    Requests without either header (non-browser clients) are allowed; browsers
    always send Origin on POST, and the cookie is samesite=lax.
    """
    source = request.headers.get("origin") or request.headers.get("referer")
    if not source:
        return
    if source == "null" or urlsplit(source).netloc != request.headers.get("host", request.url.netloc):
        raise ApiError(403, "Cross-site request refused.")


def _client(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def login_page(request: Request, error: str = "", status: int = 200) -> HTMLResponse:
    settings = request.app.state.settings
    brand = request.app.state.brand.public()
    product = html.escape(brand["product_name"])
    accent = brand["colors"].get("accent", "#4f46e5")
    nav = brand["colors"].get("nav", "#1f2937")
    hint = (
        '<p class="hint">Demo mode: user <b>admin</b>, password <b>admin</b>.</p>'
        if settings.demo
        else ""
    )
    err = f'<p class="error" role="alert">{html.escape(error)}</p>' if error else ""
    nonce = secrets.token_urlsafe(16)
    logo = (
        f'<img src="{html.escape(brand["logo_url"])}" alt="" width="40" height="40">'
        if brand["logo_url"]
        else ""
    )
    body = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Log in · {product}</title>
<style nonce="{nonce}">
body{{margin:0;min-height:100vh;display:grid;place-items:center;background:{nav};
font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;color:#1f2937}}
form{{background:#fff;padding:32px;border-radius:14px;width:min(340px,90vw);box-shadow:0 10px 40px #0003}}
h1{{font-size:20px;margin:12px 0 20px}} label{{display:block;font-size:13px;margin:12px 0 4px}}
input{{width:100%;box-sizing:border-box;padding:10px;border:1px solid #d1d5db;border-radius:8px;font:inherit}}
button{{margin-top:20px;width:100%;padding:11px;border:0;border-radius:8px;background:{accent};color:#fff;font:inherit;font-weight:600;cursor:pointer}}
.hint{{font-size:13px;background:#f3f4f6;padding:10px;border-radius:8px}} .error{{color:#b91c1c;font-size:13px}}
</style></head><body>
<form method="post" action="/login">{logo}<h1>Log in to {product}</h1>{hint}{err}
<label for="u">User</label><input id="u" name="username" autocomplete="username" required autofocus>
<label for="p">Password</label><input id="p" name="password" type="password" autocomplete="current-password" required>
<button type="submit">Log in</button></form></body></html>"""
    headers = {"Cache-Control": "no-store", "Content-Security-Policy": content_security_policy(style_nonce=nonce)}
    if status == 429:
        headers["Retry-After"] = str(WINDOW_SECONDS // 5)
    return HTMLResponse(body, status_code=status, headers=headers)


def _check_credentials(request: Request, settings, username: str, password: str):
    """(ok, account): account is None for the admin from the environment.

    Both branches cost one scrypt run, so the response time does not tell
    whether a user name is the admin's.
    """
    key = settings.secret_key.encode()
    given = hmac.new(key, username.strip().lower().encode(), hashlib.sha256).digest()
    admin = hmac.new(key, settings.admin_user.strip().lower().encode(), hashlib.sha256).digest()
    if hmac.compare_digest(given, admin):
        burn_time(password)
        ok = hmac.compare_digest(
            admin_fingerprint(settings, password), admin_fingerprint(settings, settings.admin_password)
        )
        return ok, None
    account = request.app.state.accounts.authenticate(username, password)
    return account is not None, account


def router() -> APIRouter:
    r = APIRouter()

    @r.get("/login")
    def get_login(request: Request):
        if logged_in(request):
            return RedirectResponse("/", status_code=303)
        return login_page(request)

    @r.post("/login")
    async def post_login(request: Request, username: str = Form(""), password: str = Form("")):
        same_origin(request)
        settings = request.app.state.settings
        limiter: LoginLimiter = request.app.state.login_limiter
        attempt = limiter.reserve(username, _client(request))
        if attempt is None:
            return login_page(request, "Too many failed attempts. Try again in a few minutes.", 429)
        if attempt.delay:
            # Many failures from this address: slow down, without holding a worker thread.
            await asyncio.sleep(attempt.delay)
        ok, account = await run_in_threadpool(_check_credentials, request, settings, username, password)
        if not ok:
            return login_page(request, "User or password is not correct.", 401)
        limiter.succeeded(attempt)
        principal = "env" if account is None else f"account:{account.id}"
        ended = await run_in_threadpool(sessions_ended_at, request, principal)
        # A fresh session on every login.
        request.session.clear()
        request.session["nonce"] = secrets.token_urlsafe(12)
        request.session["iat"] = max(time.time(), ended + 0.001)
        if account is None:
            request.session["kind"] = "env"
            request.session["user"] = settings.admin_user
            request.session["fp"] = admin_fingerprint(settings, settings.admin_password)
        else:
            request.session["kind"] = "account"
            request.session["uid"] = account.id
            request.session["fp"] = fingerprint(account.password_hash)
        return RedirectResponse("/", status_code=303)

    @r.post("/logout")
    def logout(request: Request):
        same_origin(request)
        principal = _principal(request.session)
        if principal is not None and identity(request) is not None:
            end_sessions(request, principal)
        request.session.clear()
        return RedirectResponse("/login", status_code=303)

    return r
