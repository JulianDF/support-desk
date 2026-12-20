"""Security headers on every response.

The front end loads its script and stylesheet from this server and uses no
inline script or event handler attributes, so scripts are limited to 'self'.
Style attributes stay allowed (style-src-attr): the interface sets a few sizes
and the brand preview colours that way. The login page carries its <style> with
a per-response nonce (see auth.login_page). Images may be data: (the empty
favicon) or blob: (the preview of a logo before it is uploaded).

Referrer-Policy is same-origin, not no-referrer: with no-referrer browsers send
"Origin: null" on same-origin form posts, which the same-origin check refuses.
"""

from __future__ import annotations

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send


def content_security_policy(style_nonce: str | None = None) -> str:
    style = "style-src 'self'" + (f" 'nonce-{style_nonce}'" if style_nonce else "")
    return "; ".join(
        [
            "default-src 'self'",
            "script-src 'self'",
            style,
            "style-src-attr 'unsafe-inline'",
            "img-src 'self' data: blob:",
            "font-src 'self'",
            "connect-src 'self'",
            "object-src 'none'",
            "base-uri 'none'",
            "form-action 'self'",
            "frame-ancestors 'none'",
        ]
    )


CSP = content_security_policy()
NO_STORE_PREFIXES = ("/api/", "/webhooks/", "/login", "/logout", "/healthz")


class SecurityHeaders:
    """Pure ASGI middleware: adds the headers unless a route already set its own value."""

    def __init__(self, app: ASGIApp, hsts: bool = False):
        self.app = app
        self.hsts = hsts

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path: str = scope.get("path", "")
        no_store = path.startswith(NO_STORE_PREFIXES)

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                message.setdefault("headers", [])
                headers = MutableHeaders(scope=message)
                headers.setdefault("Content-Security-Policy", CSP)
                headers.setdefault("X-Content-Type-Options", "nosniff")
                headers.setdefault("X-Frame-Options", "DENY")
                headers.setdefault("Referrer-Policy", "same-origin")
                headers.setdefault("Cross-Origin-Opener-Policy", "same-origin")
                headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
                if self.hsts:
                    headers.setdefault("Strict-Transport-Security", "max-age=15552000")
                if no_store:
                    headers["Cache-Control"] = "no-store"
            await send(message)

        await self.app(scope, receive, send_with_headers)
