"""Run the app: python -m support_desk"""

from __future__ import annotations

import logging
import sys

import uvicorn

from support_desk.config import ConfigError, Settings, load_settings


def server_options(settings: Settings) -> dict:
    """Options for uvicorn. Forwarded headers (client address, scheme) are believed only
    from SUPPORT_DESK_TRUSTED_PROXIES, so the login limits see each client's own address."""
    return {
        "host": settings.host,
        "port": settings.port,
        "proxy_headers": True,
        "forwarded_allow_ips": settings.trusted_proxies,
        "server_header": False,
    }


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    from support_desk.web.app import create_app

    try:
        settings = load_settings()
        app = create_app(settings)
    except ConfigError as exc:
        print(exc, file=sys.stderr)
        return 2
    if settings.demo:
        logging.getLogger("support_desk").info("Demo mode: log in as admin / admin.")
    elif not settings.secure_cookies:
        logging.getLogger("support_desk").warning(
            "SUPPORT_DESK_SECURE_COOKIES=0: session cookies are also sent over plain HTTP. "
            "Use this only for testing."
        )
    uvicorn.run(app, **server_options(settings))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
