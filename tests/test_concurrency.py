"""Optimistic saves and the read path: no change is lost to a concurrent stale save."""

from __future__ import annotations

import asyncio
import threading
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from support_desk import service
from support_desk.config import load_settings
from support_desk.models import Account
from support_desk.service import Desk
from support_desk.store import StaleTicket, Store, Tx
from support_desk.team import load_team
from support_desk.web.app import create_app
from tests.fakes import (
    EXAMPLE_TEAM,
    NOW,
    FakeCRM,
    FakeKB,
    FakeModel,
    FakeTicketing,
    FixedClock,
    incoming,
)


@pytest.fixture
def desk(tmp_path):
    # A file database, so that two transactions on two threads really are separate.
    store = Store(f"sqlite:///{tmp_path / 'desk.db'}")
    store.create_all()
    return Desk(
        team=load_team(EXAMPLE_TEAM),
        store=store,
        clock=FixedClock(),
        ticketing=FakeTicketing(),
        crm=FakeCRM({"pat@example.test": Account(id="A", tier="Gold")}),
        kb=FakeKB(),
        model=FakeModel(),
    )


def in_thread(fn):
    """Run `fn` to completion on another thread, as a concurrent request would."""
    errors = []

    def run():
        try:
            fn()
        except Exception as exc:  # pragma: no cover - reported below
            errors.append(exc)

    th = threading.Thread(target=run)
    th.start()
    th.join()
    if errors:
        raise errors[0]


def commit_change(store: Store, ticket_id: str, **fields) -> None:
    with store.transaction() as tx:
        t = tx.get(ticket_id)
        for k, v in fields.items():
            setattr(t, k, v)
        tx.save(t)


async def test_stale_save_in_the_same_transaction_is_refused(desk):
    t = await desk.ingest(incoming())
    with pytest.raises(StaleTicket):
        with desk.store.transaction() as tx:
            stale = tx.get(t.id)
            in_thread(lambda: commit_change(desk.store, t.id, closing="changed meanwhile"))
            stale.manual = "would overwrite the concurrent change"
            tx.save(stale)
    after = desk.get_ticket(t.id)
    assert after.closing == "changed meanwhile" and after.manual == ""


async def test_stale_save_from_an_earlier_transaction_is_refused(desk):
    t = await desk.ingest(incoming())
    stale = desk.get_ticket(t.id)
    commit_change(desk.store, t.id, closing="changed meanwhile")
    stale.manual = "stale"
    with pytest.raises(StaleTicket):
        with desk.store.transaction() as tx:
            tx.save(stale)
    assert desk.get_ticket(t.id).closing == "changed meanwhile"


async def test_list_tickets_does_not_overwrite_a_concurrent_approval(desk, monkeypatch):
    """Port of the race proof of concept: the state poll used to save stale documents."""
    t = await desk.ingest(incoming())
    desk.clock.at = NOW + timedelta(hours=5)  # past the Gold P2 target: the flag flips now
    original = service.sla.refresh_breach
    fired = []

    def refresh_with_concurrent_approval(team, ticket, now):
        if not fired:
            fired.append(True)
            in_thread(lambda: asyncio.run(desk.approve(t.id, t.owner)))
        return original(team, ticket, now)

    monkeypatch.setattr(service.sla, "refresh_breach", refresh_with_concurrent_approval)
    listed = desk.list_tickets()
    monkeypatch.setattr(service.sla, "refresh_breach", original)

    assert fired and listed[0].sla_breached is True
    after = desk.get_ticket(t.id)
    assert len(after.approved) == 1 and after.approved[0].note_ref == "note-1"
    assert "approved" in [e.type for e in after.history]
    assert after.sla_breached is True  # recorded by the targeted update
    assert len(desk.ticketing.notes) == 1


async def test_breach_flag_is_recorded_without_saving_the_ticket(desk):
    t = await desk.ingest(incoming())
    before = desk.get_ticket(t.id)
    desk.clock.at = NOW + timedelta(hours=5)
    desk.list_tickets()
    after = desk.get_ticket(t.id)
    assert after.sla_breached is True and before.sla_breached is False
    assert after._version == before._version  # the document was not rewritten
    # Sticky: a later priority change with a longer target keeps the breach.
    t = await desk.set_priority(t.id, "P4", t.owner)
    assert desk.get_ticket(t.id).sla_breached is True


async def test_a_conflicting_use_case_is_retried_on_a_fresh_load(desk, monkeypatch):
    t = await desk.ingest(incoming())
    original = Tx.save
    calls = []

    def save_after_a_concurrent_change(self, ticket):
        calls.append(ticket.id)
        if len(calls) == 1:
            in_thread(lambda: commit_change(desk.store, t.id, closing="concurrent closing"))
        return original(self, ticket)

    monkeypatch.setattr(Tx, "save", save_after_a_concurrent_change)
    await desk.set_priority(t.id, "P1", t.owner)
    monkeypatch.setattr(Tx, "save", original)

    after = desk.get_ticket(t.id)
    assert after.priority == "P1" and after.closing == "concurrent closing"
    assert len(calls) >= 3  # first attempt, the concurrent change, the retry


async def test_persistent_conflict_is_reported(desk, monkeypatch):
    t = await desk.ingest(incoming())

    def always_stale(self, ticket):
        raise StaleTicket(ticket.id)

    monkeypatch.setattr(Tx, "save", always_stale)
    with pytest.raises(StaleTicket):
        await desk.set_priority(t.id, "P1", t.owner)


def test_conflict_is_a_409_through_the_api(tmp_path, monkeypatch):
    settings = load_settings(
        {
            "SUPPORT_DESK_MODE": "demo",
            "DATABASE_URL": "sqlite://",
            "SUPPORT_DESK_BRAND_DIR": str(tmp_path / "brand"),
        }
    )
    c = TestClient(create_app(settings))
    c.post("/login", data={"username": "admin", "password": "admin"}, follow_redirects=False)
    first = c.get("/api/state").json()["tickets"][0]
    assert c.post("/api/me", json={"staff_id": first["owner"]}).status_code == 200

    def always_stale(self, ticket):
        raise StaleTicket(ticket.id)

    monkeypatch.setattr(Tx, "save", always_stale)
    r = c.post(f"/api/tickets/{first['id']}/priority", json={"priority": "P1"})
    assert r.status_code == 409
    assert "changed by someone else" in r.json()["error"]


async def test_database_from_before_the_version_column_keeps_working(tmp_path):
    url = f"sqlite:///{tmp_path / 'old.db'}"
    store = Store(url)
    store.create_all()
    desk = Desk(team=load_team(EXAMPLE_TEAM), store=store, clock=FixedClock(), model=FakeModel())
    t = await desk.ingest(incoming())
    store.dispose()

    # Rebuild the tickets table as the earlier release created it.
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE tickets RENAME TO tickets_new"))
        conn.execute(text(
            "CREATE TABLE tickets (id VARCHAR(64) PRIMARY KEY, external_id VARCHAR(128) UNIQUE, "
            "owner VARCHAR(64), status VARCHAR(16), created_at DATETIME, doc JSON)"
        ))
        conn.execute(text(
            "INSERT INTO tickets SELECT id, external_id, owner, status, created_at, doc FROM tickets_new"
        ))
        conn.execute(text("DROP TABLE tickets_new"))
    engine.dispose()

    store = Store(url)
    store.create_all()  # adds the missing columns
    desk = Desk(team=load_team(EXAMPLE_TEAM), store=store, clock=FixedClock(), model=FakeModel())
    loaded = desk.get_ticket(t.id)
    assert loaded._version == 1 and loaded.sla_breached is False
    changed = await desk.set_priority(t.id, "P1", t.owner)
    assert changed.priority == "P1" and desk.get_ticket(t.id)._version == 2
