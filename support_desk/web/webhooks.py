"""Inbound webhooks from the ticketing system.

The body is read with a hard size cap (a declared Content-Length over the cap
is refused before anything is read), then verified; a bad signature gets 401.
Verified events are parsed, duplicates are ignored, and a new event is written
to the store's inbox before the 202 answer. The intake worker (intake.py)
processes it from there, so an error or a crash after the answer cannot lose
the ticket.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, BackgroundTasks, Request
from fastapi.responses import JSONResponse
from sqlalchemy.exc import IntegrityError

log = logging.getLogger(__name__)

MAX_BODY = 1024 * 1024


class _TooLarge(Exception):
    pass


async def read_capped(request: Request, limit: int = MAX_BODY) -> bytes:
    """The request body, refusing more than `limit` bytes whatever the headers say."""
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            if int(declared) > limit:
                raise _TooLarge
        except ValueError:
            raise _TooLarge from None  # an unreadable length is refused too
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise _TooLarge
        chunks.append(chunk)
    return b"".join(chunks)


def router() -> APIRouter:
    r = APIRouter()

    @r.post("/webhooks/{ticketing}")
    async def webhook(request: Request, ticketing: str, background: BackgroundTasks):
        desk = request.app.state.desk
        system = desk.ticketing
        if system is None or system.name != ticketing:
            return JSONResponse({"error": "Unknown ticketing system."}, status_code=404)
        try:
            body = await read_capped(request)
        except _TooLarge:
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
        try:
            with desk.store.transaction() as tx:
                existing = tx.get_by_external(incoming.external_id)
                if existing is not None and not (existing.intake_pending or existing.intake_error):
                    status, event_id = "duplicate", 0
                else:
                    status, event_id = tx.add_event(
                        system.name, incoming.external_id, incoming.model_dump(mode="json"), desk.now()
                    )
        except IntegrityError:  # the same event recorded by a concurrent delivery
            status = "duplicate"
        if status == "duplicate":
            return JSONResponse({"status": "duplicate"}, status_code=202)
        # The event is stored; processing starts once the answer has been sent.
        background.add_task(request.app.state.intake.process, event_id)
        return JSONResponse({"status": "accepted", "external_id": incoming.external_id}, status_code=202)

    return r
