"""Login, session checks and the same-origin check.

One desk login (spec section 8). The session cookie is signed with the secret
key by Starlette's SessionMiddleware (httponly, samesite=lax).
"""

from __future__ import annotations

import hmac
import html
import time
from collections import defaultdict, deque
from urllib.parse import urlsplit

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


class NotLoggedIn(Exception):
    """Raised for page requests without a session; answered with a redirect."""


MAX_FAILURES = 5
WINDOW_SECONDS = 300


class LoginLimiter:
    """Simple in-process limit on failed logins per client address."""

    def __init__(self, max_failures: int = MAX_FAILURES, window: float = WINDOW_SECONDS):
        self.max = max_failures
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


def logged_in(request: Request) -> bool:
    return bool(request.session.get("user"))


def require_session(request: Request) -> None:
    if not logged_in(request):
        raise ApiError(401, "Log in first.")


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
        key = _client(request)
        if limiter.blocked(key):
            return login_page(request, "Too many failed attempts. Try again in a few minutes.", 429)
        ok_user = hmac.compare_digest(username.encode(), settings.admin_user.encode())
        ok_pass = hmac.compare_digest(password.encode(), settings.admin_password.encode())
        if not (ok_user and ok_pass):
            limiter.fail(key)
            return login_page(request, "User or password is not correct.", 401)
        limiter.clear(key)
        request.session.clear()
        request.session["user"] = settings.admin_user
        return RedirectResponse("/", status_code=303)

    @r.post("/logout")
    def logout(request: Request):
        same_origin(request)
        request.session.clear()
        return RedirectResponse("/login", status_code=303)

    return r
