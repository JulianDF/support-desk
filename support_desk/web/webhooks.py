"""Inbound webhooks from the ticketing system.

The raw body is verified first; a bad signature gets 401. Verified events are
parsed, duplicates are ignored, and new tickets are ingested after the 202
response has been sent.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, BackgroundTasks, Request
from fastapi.responses import JSONResponse

log = logging.getLogger(__name__)

MAX_BODY = 1024 * 1024


def router() -> APIRouter:
    r = APIRouter()

    @r.post("/webhooks/{ticketing}")
    async def webhook(request: Request, ticketing: str, background: BackgroundTasks):
        desk = request.app.state.desk
        system = desk.ticketing
        if system is None or system.name != ticketing:
            return JSONResponse({"error": "Unknown ticketing system."}, status_code=404)
        body = await request.body()
        if len(body) > MAX_BODY:
            return JSONResponse({"error": "Payload too large."}, status_code=413)
        if not system.verify_webhook(request.headers, body):
            return JSONResponse({"error": "Invalid signature."}, status_code=401)
        try:
            incoming = system.parse_webhook(body)
        except Exception as exc:
            log.warning("Webhook could not be parsed: %s", exc)
            return JSONResponse({"error": "Payload could not be read."}, status_code=400)
        if incoming is None:
            return JSONResponse({"status": "ignored"}, status_code=202)
        with desk.store.transaction() as tx:
            duplicate = tx.exists_external(incoming.external_id)
        if duplicate:
            return JSONResponse({"status": "duplicate"}, status_code=202)

        async def run() -> None:
            try:
                await desk.ingest(incoming)
            except Exception:
                log.exception("Ingest failed for %s", incoming.external_id)

        background.add_task(run)
        return JSONResponse({"status": "accepted", "external_id": incoming.external_id}, status_code=202)

    return r
