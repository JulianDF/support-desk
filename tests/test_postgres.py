"""Store-level scenarios against a real PostgreSQL server (the rest of the suite uses SQLite).

Opt in by pointing SUPPORT_DESK_TEST_DATABASE_URL at a throwaway database, for example
`postgresql+psycopg://postgres:postgres@localhost:5432/postgres`. Every test works in its own
schema, which is dropped afterwards, so the database itself is left as it was.
"""

from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError

from support_desk.models import Handoff, Ticket
from support_desk.store import StaleTicket, Store
from support_desk.wiring import MODE_KEY, check_mode
from tests.fakes import NOW

URL = os.environ.get("SUPPORT_DESK_TEST_DATABASE_URL", "")

pytestmark = pytest.mark.skipif(not URL, reason="SUPPORT_DESK_TEST_DATABASE_URL is not set")


@pytest.fixture
def pg():
    """A Store on a fresh schema; `pg.schema` names it. Dropped at the end of the test."""
    schema = "t_" + uuid.uuid4().hex[:12]
    admin = create_engine(URL, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    url = make_url(URL).update_query_dict({"options": f"-csearch_path={schema}"})
    store = Store(url.render_as_string(hide_password=False))
    store.schema = schema
    try:
        yield store
    finally:
        store.dispose()
        with admin.connect() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


def make_ticket(tid="T1", owner="agent-1", status="Open", created_at: datetime = NOW) -> Ticket:
    return Ticket(
        id=tid, external_id=tid, subject="s", preview="p", customer_name="c", customer_email="c@x.test",
        inquiry="Technical", skill="Integrations", language="English", tier="Gold", priority="P2",
        owner=owner, status=status, created_at=created_at,
    )


def test_it_is_postgres(pg):
    assert pg.engine.dialect.name == "postgresql"


def test_create_all_makes_the_tables_and_is_repeatable(pg):
    pg.create_all()
    pg.create_all()
    tables = set(inspect(pg.engine).get_table_names(schema=pg.schema))
    assert {"tickets", "inbox", "meta", "settings", "connector_log", "users"} <= tables


def test_startup_upgrades_an_older_ticket_table(pg):
    with pg.engine.begin() as conn:  # the ticket table as the first release created it
        conn.execute(text(
            "CREATE TABLE tickets (id VARCHAR(64) PRIMARY KEY, external_id VARCHAR(128) UNIQUE, "
            "owner VARCHAR(64), status VARCHAR(16), created_at TIMESTAMPTZ, doc JSON)"
        ))
        t = make_ticket()
        t.sync_error = "Ticketing update failed"
        t.pending = Handoff(from_id="agent-1", to_id="agent-2", fields=t.fields, specialist=False, note="",
                            time=NOW, why=[], fallback=False)
        conn.execute(
            text("INSERT INTO tickets (id, external_id, owner, status, created_at, doc) "
                 "VALUES (:i, :e, :o, :s, :c, CAST(:d AS JSON))"),
            {"i": t.id, "e": t.external_id, "o": t.owner, "s": t.status, "c": NOW, "d": t.model_dump_json()},
        )
    pg.create_all()
    cols = {c["name"] for c in inspect(pg.engine).get_columns("tickets")}
    assert {"sla_breached", "version", "pending_to", "sync_error"} <= cols
    with pg.transaction() as tx:
        assert tx.load_counts() == {"agent-1": 1, "agent-2": 1}  # derived columns were back-filled
        assert tx.sync_error_ids() == ["T1"]
        got = tx.get("T1")
        assert got is not None and got.sla_breached is False


def test_optimistic_version_conflict(pg):
    pg.create_all()
    with pg.transaction() as tx:
        tx.save(make_ticket())
    with pg.transaction() as tx:
        first = tx.get("T1")
    with pg.transaction() as tx:
        winner = tx.get("T1")
        winner.closing = "first writer"
        tx.save(winner)
    first.closing = "second writer"
    with pytest.raises(StaleTicket):
        with pg.transaction() as tx:
            tx.save(first)
    with pg.transaction() as tx:
        assert tx.get("T1").closing == "first writer"


def test_concurrent_commit_during_a_transaction_is_a_conflict(pg):
    pg.create_all()
    with pg.transaction() as tx:
        tx.save(make_ticket())
    with pytest.raises(StaleTicket):
        with pg.transaction() as tx:
            stale = tx.get("T1")
            with pg.transaction() as other:  # a second connection commits first
                t = other.get("T1")
                t.closing = "other"
                other.save(t)
            stale.closing = "mine"
            tx.save(stale)
    with pg.transaction() as tx:
        assert tx.get("T1").closing == "other"


def test_inbox_new_duplicate_and_requeue(pg):
    pg.create_all()
    with pg.transaction() as tx:
        state, event_id = tx.add_event("jira", "EXT-1", {"a": 1}, NOW)
        assert state == "new"
        assert tx.add_event("jira", "EXT-1", {"a": 1}, NOW) == ("duplicate", event_id)
    with pg.transaction() as tx:
        assert tx.pending_event_ids() == [event_id]
        row = tx.record_attempt(event_id, "boom", NOW, give_up_after=1)
        assert row.status == "failed" and row.last_error == "boom"
    with pg.transaction() as tx:
        assert tx.add_event("jira", "EXT-1", {"a": 2}, NOW + timedelta(minutes=1)) == ("requeued", event_id)
        assert tx.event(event_id).status == "pending" and tx.event(event_id).attempts == 0
        tx.record_attempt(event_id, None, NOW, give_up_after=3)
    with pg.transaction() as tx:
        assert tx.event(event_id).status == "done" and tx.event(event_id).payload == {}
        assert tx.add_event("jira", "EXT-1", {}, NOW)[0] == "duplicate"


def test_inbox_unique_external_id_is_enforced_by_the_database(pg):
    pg.create_all()
    from support_desk.store import InboxRow

    with pytest.raises(IntegrityError):
        with pg.transaction() as tx:
            for _ in range(2):  # bypasses add_event's own check, as a racing delivery would
                tx.s.add(InboxRow(system="jira", external_id="EXT-9", payload={}, status="pending", attempts=0,
                                  received_at=NOW, updated_at=NOW))
                tx.s.flush()


def test_mode_marker(pg):
    pg.create_all()
    check_mode(pg, "live")
    with pg.transaction() as tx:
        assert tx.get_meta(MODE_KEY) == "live"
    check_mode(pg, "live")
    with pytest.raises(Exception, match="set up by live mode"):
        check_mode(pg, "demo")
    with pg.transaction() as tx:
        assert tx.get_meta(MODE_KEY) == "live"


def test_workload_query(pg):
    pg.create_all()
    with pg.transaction() as tx:
        tx.save(make_ticket("A", owner="agent-1"))
        tx.save(make_ticket("B", owner="agent-1"))
        tx.save(make_ticket("C", owner="agent-1", status="Resolved"))
        tx.save(make_ticket("D", owner="agent-2", status="Waiting"))
        pending = make_ticket("E", owner="agent-2")
        pending.pending = Handoff(from_id="agent-2", to_id="agent-3", fields=pending.fields, specialist=False,
                                  note="", time=NOW, why=[], fallback=False)
        tx.save(pending)
    with pg.transaction() as tx:
        # Open tickets count for their owner; an unaccepted handoff also counts for the recipient.
        assert tx.load_counts() == {"agent-1": 2, "agent-2": 1, "agent-3": 1}


def test_breach_flag_is_a_targeted_update(pg):
    pg.create_all()
    with pg.transaction() as tx:
        tx.save(make_ticket("A"))
        tx.save(make_ticket("B"))
    with pg.transaction() as tx:
        before = tx.get("A")
    with pg.transaction() as tx:
        tx.mark_breached(["A"])
        tx.mark_breached([])
    with pg.transaction() as tx:
        a, b = tx.get("A"), tx.get("B")
        assert a.sla_breached is True and b.sla_breached is False
        assert a._version == before._version  # the version did not move
    before.closing = "saved after the flag was set"
    with pg.transaction() as tx:  # so a ticket loaded earlier still saves, and the flag stays
        tx.save(before)
    with pg.transaction() as tx:
        assert tx.get("A").sla_breached is True
