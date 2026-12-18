"""Login, sessions, roles and the same-origin check.

The admin account comes from the environment; rep accounts live in the users
table (support_desk.accounts). The session cookie is signed with the secret
key by Starlette's SessionMiddleware (httponly, samesite=lax). Every request
re-checks that the account still exists, is active and is linked to a staff
member in the team file, and that its password has not changed since login.
"""

from __future__ import annotations

import hmac
import html
import secrets
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from urllib.parse import urlsplit

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from support_desk.accounts import Accounts, fingerprint


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


class NotLoggedIn(Exception):
    """Raised for page requests without a session; answered with a redirect."""


MAX_FAILURES = 5  # per user name and address
MAX_ADDRESS_FAILURES = 20  # per address, whatever the user name
WINDOW_SECONDS = 300


class LoginLimiter:
    """Simple in-process limit on failed logins per user name and address, and per address."""

    def __init__(
        self,
        max_failures: int = MAX_FAILURES,
        window: float = WINDOW_SECONDS,
        max_address_failures: int = MAX_ADDRESS_FAILURES,
    ):
        self.max = max_failures
        self.max_address = max_address_failures
        self.window = window
        self.failures: dict[str, deque] = defaultdict(deque)

    def _trim(self, key: str) -> deque:
        q = self.failures[key]
        cutoff = time.monotonic() - self.window
        while q and q[0] < cutoff:
            q.popleft()
        return q

    def blocked(self, key: str) -> bool:
        return len(self._trim(key)) >= self.max

    def fail(self, key: str) -> None:
        self._trim(key).append(time.monotonic())

    def clear(self, key: str) -> None:
        self.failures.pop(key, None)

    def address_blocked(self, address: str) -> bool:
        return len(self._trim("@address:" + address)) >= self.max_address

    def fail_address(self, address: str) -> None:
        self._trim("@address:" + address).append(time.monotonic())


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


def _resolve(request: Request) -> Identity | None:
    session = request.session
    kind = session.get("kind")
    if kind == "env":
        settings = request.app.state.settings
        if session.get("user") != settings.admin_user:
            return None
        return Identity(user=settings.admin_user, role="admin", account_id=None, staff_id=None)
    if kind == "account":
        accounts: Accounts = request.app.state.accounts
        uid = session.get("uid")
        if not isinstance(uid, int):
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
    logo = (
        f'<img src="{html.escape(brand["logo_url"])}" alt="" width="40" height="40">'
        if brand["logo_url"]
        else ""
    )
    body = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Log in · {product}</title>
<style>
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
    return HTMLResponse(body, status_code=status, headers={"Cache-Control": "no-store"})


def router() -> APIRouter:
    r = APIRouter()

    @r.get("/login")
    def get_login(request: Request):
        if logged_in(request):
            return RedirectResponse("/", status_code=303)
        return login_page(request)

    @r.post("/login")
    def post_login(request: Request, username: str = Form(""), password: str = Form("")):
        same_origin(request)
        settings = request.app.state.settings
        limiter: LoginLimiter = request.app.state.login_limiter
        address = _client(request)
        name_key = f"{username.strip().lower()}|{address}"
        if limiter.blocked(name_key) or limiter.address_blocked(address):
            return login_page(request, "Too many failed attempts. Try again in a few minutes.", 429)
        ok_user = hmac.compare_digest(username.strip().lower().encode(), settings.admin_user.lower().encode())
        ok_pass = hmac.compare_digest(password.encode(), settings.admin_password.encode())
        account = None
        if not (ok_user and ok_pass):
            if not ok_user:
                account = request.app.state.accounts.authenticate(username, password)
            if account is None:
                limiter.fail(name_key)
                limiter.fail_address(address)
                return login_page(request, "User or password is not correct.", 401)
        limiter.clear(name_key)
        # A fresh session on every login.
        request.session.clear()
        request.session["nonce"] = secrets.token_urlsafe(12)
        if account is None:
            request.session["kind"] = "env"
            request.session["user"] = settings.admin_user
        else:
            request.session["kind"] = "account"
            request.session["uid"] = account.id
            request.session["fp"] = fingerprint(account.password_hash)
        return RedirectResponse("/", status_code=303)

    @r.post("/logout")
    def logout(request: Request):
        same_origin(request)
        request.session.clear()
        return RedirectResponse("/login", status_code=303)

    return r
