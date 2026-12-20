"""FastAPI application factory."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from starlette.concurrency import run_in_threadpool
from starlette.middleware.sessions import SessionMiddleware

from support_desk.accounts import AccountError, Accounts, burn_time
from support_desk.config import Settings, load_settings
from support_desk.intake import IntakeWorker
from support_desk.rules.workflow import WorkflowError
from support_desk.service import TicketNotFound
from support_desk.store import StaleTicket, Store
from support_desk.web import api, auth, brand, webhooks
from support_desk.web.auth import ApiError, logged_in
from support_desk.web.security import SecurityHeaders

log = logging.getLogger(__name__)


def create_app(settings: Settings | None = None, store: Store | None = None) -> FastAPI:
    settings = settings or load_settings()
    from support_desk.wiring import build

    wiring = build(settings, store)

    intake = IntakeWorker(wiring.desk)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        intake.start()  # events a previous run accepted but did not finish
        # Prepare the dummy hash now, so the first login for an unknown name is not slower.
        await run_in_threadpool(burn_time, "")
        yield
        await intake.stop()

    app = FastAPI(title="Support Desk", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.settings = settings
    app.state.desk = wiring.desk
    app.state.intake = intake
    app.state.demo = wiring.demo
    app.state.brand = brand.BrandStore(settings.default_brand_dir, settings.brand_dir)
    app.state.login_limiter = auth.LoginLimiter()
    app.state.accounts = Accounts(
        wiring.desk.store, [s.id for s in wiring.desk.team.staff], settings.admin_user
    )

    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.secret_key,
        session_cookie="support_desk_session",
        max_age=settings.session_max_age,
        same_site="lax",
        https_only=settings.secure_cookies,
    )
    app.add_middleware(SecurityHeaders, hsts=settings.secure_cookies)

    @app.exception_handler(ApiError)
    async def _api_error(request: Request, exc: ApiError):
        return JSONResponse({"error": exc.message}, status_code=exc.status)

    @app.exception_handler(AccountError)
    async def _account_error(request: Request, exc: AccountError):
        return JSONResponse({"error": exc.message}, status_code=exc.status)

    @app.exception_handler(WorkflowError)
    async def _workflow_error(request: Request, exc: WorkflowError):
        return JSONResponse({"error": str(exc)}, status_code=409)

    @app.exception_handler(StaleTicket)
    async def _stale(request: Request, exc: StaleTicket):
        return JSONResponse({"error": exc.message}, status_code=409)

    @app.exception_handler(TicketNotFound)
    async def _not_found(request: Request, exc: TicketNotFound):
        return JSONResponse({"error": "Ticket not found."}, status_code=404)

    @app.exception_handler(RequestValidationError)
    async def _invalid(request: Request, exc: RequestValidationError):
        first = exc.errors()[0] if exc.errors() else {}
        where = ".".join(str(p) for p in first.get("loc", []) if p != "body")
        return JSONResponse(
            {"error": f"Invalid request: {where} {first.get('msg', '')}".strip()}, status_code=422
        )

    @app.get("/healthz")
    def healthz():
        # Public (the container health check uses it): a bare status only.
        # The mode and intake counts are at /api/health for the admin.
        return {"status": "ok"}

    app.include_router(auth.router())
    app.include_router(brand.router(auth.require_session, auth.require_admin, auth.same_origin))
    app.include_router(api.router())
    app.include_router(webhooks.router())

    static_dir = settings.static_dir.resolve()

    @app.get("/")
    def index(request: Request):
        if not logged_in(request):
            return RedirectResponse("/login", status_code=303)
        return FileResponse(static_dir / "index.html", headers={"Cache-Control": "no-cache"})

    @app.get("/{asset:path}")
    def static_file(request: Request, asset: str):
        if asset.startswith(("api/", "webhooks/")):
            return JSONResponse({"error": "Not found."}, status_code=404)
        if not logged_in(request):
            return RedirectResponse("/login", status_code=303)
        path = (static_dir / asset).resolve()
        if static_dir not in path.parents or not path.is_file() or path.name == "README.txt":
            return Response(status_code=404)
        return FileResponse(path, headers={"Cache-Control": "no-cache"})

    return app
