"""Run the app: python -m support_desk"""

from __future__ import annotations

import logging
import sys

import uvicorn

from support_desk.config import ConfigError, load_settings


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    try:
        settings = load_settings()
    except ConfigError as exc:
        print(exc, file=sys.stderr)
        return 2
    from support_desk.web.app import create_app

    app = create_app(settings)
    if settings.demo:
        logging.getLogger("support_desk").info("Demo mode: log in as admin / admin.")
    uvicorn.run(app, host=settings.host, port=settings.port, proxy_headers=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
