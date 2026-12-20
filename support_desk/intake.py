"""Processing of incoming ticket events from the store's inbox.

The webhook writes each verified event to the inbox before it answers 202, so
an event survives an error or a crash after the answer. This worker runs the
intake pipeline for each event with a concurrency limit, retries a failing
event with growing pauses, and gives up after a fixed number of attempts. A
failed event stays in the inbox with its error (logged at ERROR, counted in
the admin-only /api/health and in the admin state), and a redelivery of the same event by the
ticketing system queues it again. On start-up, events a previous run left
unprocessed are picked up.

The worker is single-process: two app processes sharing one database may
both pick up an event at start-up. The intake pipeline is idempotent per
external id, so the second one finds the ticket and stops.

The same worker retries failed write-backs to the ticketing system (owner,
inquiry type, priority) in the background, a bounded number of times with
growing pauses. The failure is stored on the ticket, so tickets still marked
with one are picked up again at start-up; after the last attempt the warning
stays on the ticket and the next change to it, or the next start, tries again.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable

from support_desk.models import IncomingTicket
from support_desk.service import Desk, error_category

log = logging.getLogger(__name__)

CONCURRENCY = 4  # events processed at the same time
MAX_ATTEMPTS = 5  # attempts per event before it is marked failed
BACKOFF = (2.0, 10.0, 30.0, 120.0)  # pause before the 2nd, 3rd, ... attempt (seconds)
SYNC_BACKOFF = (10.0, 60.0, 300.0, 900.0, 1800.0)  # pauses before each write-back retry (seconds)


class IntakeWorker:
    def __init__(
        self,
        desk: Desk,
        concurrency: int = CONCURRENCY,
        max_attempts: int = MAX_ATTEMPTS,
        backoff: Iterable[float] = BACKOFF,
        sync_backoff: Iterable[float] = SYNC_BACKOFF,
    ):
        self.desk = desk
        self.concurrency = concurrency
        self.max_attempts = max_attempts
        self.backoff = tuple(backoff) or (0.0,)
        self.sync_backoff = tuple(sync_backoff)
        self._active: set[int] = set()
        self._tasks: set[asyncio.Task] = set()
        self._syncing: set[str] = set()  # tickets with a write-back retry scheduled
        self._sync_tasks: set[asyncio.Task] = set()
        desk.on_sync_error = self.schedule_sync
        self._sem: asyncio.Semaphore | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    def _semaphore(self) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        if self._sem is None or self._loop is not loop:  # a semaphore belongs to one event loop
            self._sem, self._loop = asyncio.Semaphore(self.concurrency), loop
        return self._sem

    def _pause(self, attempts: int) -> float:
        return self.backoff[min(attempts - 1, len(self.backoff) - 1)]

    async def process(self, event_id: int) -> None:
        """Run one event to completion, retrying with pauses. Never raises."""
        if event_id in self._active:
            return
        self._active.add(event_id)
        try:
            while True:
                async with self._semaphore():
                    attempts = await self._attempt(event_id)
                if attempts is None:
                    return
                await asyncio.sleep(self._pause(attempts))
        except asyncio.CancelledError:  # shutting down: the event stays pending for the next start
            raise
        except Exception:  # the store itself failed; the event stays pending for the next start
            log.exception("Intake event %s could not be processed", event_id)
        finally:
            self._active.discard(event_id)

    async def _attempt(self, event_id: int) -> int | None:
        """One attempt. Returns the attempt count when a retry is due, else None."""
        desk = self.desk
        with desk.store.transaction() as tx:
            row = tx.event(event_id)
            if row is None or row.status != "pending":
                return None
            payload, external_id = dict(row.payload), row.external_id
        error: str | None = None
        category = ""
        try:
            await desk.ingest(IncomingTicket.model_validate(payload), resume=True)
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"[:1000]
            category = error_category(exc)
        with desk.store.transaction() as tx:
            row = tx.record_attempt(event_id, error, desk.now(), self.max_attempts)
        if error is None or row is None:
            return None
        if row.status == "failed":
            try:
                desk.intake_failed(external_id, category)
            except Exception:
                log.exception("Could not flag the ticket for %s", external_id)
            log.error(
                "Intake gave up on %s after %d attempts: %s. The event is kept as failed; "
                "a redelivery from the ticketing system queues it again.",
                external_id, row.attempts, error,
            )
            return None
        log.warning("Intake attempt %d for %s failed, will retry: %s", row.attempts, external_id, error)
        return row.attempts

    def start(self) -> int:
        """Pick up events a previous run left pending, and failed write-backs. Returns the events."""
        with self.desk.store.transaction() as tx:
            ids = tx.pending_event_ids()
            unsynced = tx.sync_error_ids()
        for event_id in ids:
            self.spawn(event_id)
        if ids:
            log.info("Resuming %d unprocessed intake event(s)", len(ids))
        for ticket_id in unsynced:
            self.schedule_sync(ticket_id)
        if unsynced:
            log.info("Retrying %d failed ticketing write-back(s)", len(unsynced))
        return len(ids)

    # ------------------------------------------------------ write-back retries

    def schedule_sync(self, ticket_id: str) -> None:
        """Retry a failed write-back in the background (once scheduled per ticket)."""
        if ticket_id in self._syncing or not self.sync_backoff:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # no event loop: the next change or start retries
            return
        self._syncing.add(ticket_id)
        self._sync_tasks.add(loop.create_task(self._retry_sync(ticket_id)))

    async def _retry_sync(self, ticket_id: str) -> None:
        try:
            for attempt, pause in enumerate(self.sync_backoff, start=1):
                await asyncio.sleep(pause)
                if await self.desk.retry_sync(ticket_id):
                    return
                log.warning("Write-back retry %d for %s failed", attempt, ticket_id)
            log.error(
                "Gave up retrying the write-back for %s after %d attempts; the warning stays on the "
                "ticket, and the next change to it or the next start tries again.",
                ticket_id, len(self.sync_backoff),
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Write-back retry for %s could not run", ticket_id)
        finally:
            self._syncing.discard(ticket_id)
            self._sync_tasks.discard(asyncio.current_task())

    async def drain_sync(self) -> None:
        """Wait for scheduled write-back retries (tests)."""
        while pending := [t for t in self._sync_tasks if not t.done()]:
            await asyncio.gather(*pending, return_exceptions=True)

    def spawn(self, event_id: int) -> None:
        task = asyncio.get_running_loop().create_task(self.process(event_id))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def drain(self) -> None:
        """Wait for every spawned task (tests, and an orderly shutdown)."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def stop(self) -> None:
        tasks = [*self._tasks, *self._sync_tasks]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def status(self, failed_limit: int = 20) -> dict:
        with self.desk.store.transaction() as tx:
            counts = tx.event_counts()
            failed = tx.failed_events(failed_limit) if counts["failed"] else []
        return {**counts, "failed_events": failed}
