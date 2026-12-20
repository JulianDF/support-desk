"""SQLAlchemy persistence. Works on Postgres (psycopg 3) and SQLite.

Tickets are stored as the full pydantic document (JSON) plus indexed scalar
columns used for lookups. Every use case runs inside one `transaction()`.

Saving a ticket is optimistic: each row has a version, and a save from a stale
load raises `StaleTicket` instead of overwriting a change committed meanwhile.
The sticky SLA breach flag also has its own column, so a read path can record
a breach with a targeted update that never touches the ticket document.

Verified webhook events are written to the `inbox` table before the webhook
answers, and processed from there (see intake.py), so a crash or an error
after the answer cannot lose a ticket.

The `meta` table records which mode (demo or live) first initialised the
database, so demo data and demo accounts can never reach live mode.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Integer,
    String,
    create_engine,
    delete,
    false,
    func,
    inspect,
    select,
    text,
    update,
)
from sqlalchemy.engine import make_url
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker
from sqlalchemy.orm.exc import StaleDataError
from sqlalchemy.pool import StaticPool

from support_desk.models import Ticket


class Base(DeclarativeBase):
    pass


class StaleTicket(RuntimeError):
    """The ticket changed after it was loaded; the save was refused."""

    message = "This ticket was changed by someone else at the same time. Reload it and try again."

    def __init__(self, ticket_id: str):
        super().__init__(f"{self.message} ({ticket_id})")
        self.ticket_id = ticket_id


class TicketRow(Base):
    __tablename__ = "tickets"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    external_id: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    owner: Mapped[str] = mapped_column(String(64), index=True)
    status: Mapped[str] = mapped_column(String(16), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    doc: Mapped[dict] = mapped_column(JSON)
    # Sticky: only ever set to true, by `save` or by `mark_breached`.
    sla_breached: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    version: Mapped[int] = mapped_column(Integer, default=1, server_default=text("1"))
    # Recipient of a pending handoff (counted in their workload); copied from the document on save.
    pending_to: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    # A write-back to the ticketing system failed and is waiting for a retry.
    sync_error: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())

    __mapper_args__ = {"version_id_col": version}


# Columns added after the first release: created on start-up when an older database lacks them.
_ADDED_TICKET_COLUMNS = {
    "sla_breached": "BOOLEAN NOT NULL DEFAULT FALSE",
    "version": "INTEGER NOT NULL DEFAULT 1",
    "pending_to": "VARCHAR(64)",
    "sync_error": "BOOLEAN NOT NULL DEFAULT FALSE",
}
# Columns whose values are copied from the ticket document: filled in when they are added.
_DERIVED_COLUMNS = {"pending_to", "sync_error"}


class MetaRow(Base):
    """Facts about the database itself, such as the mode that initialised it."""

    __tablename__ = "meta"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(String(255))


class SettingRow(Base):
    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    value: Mapped[Any] = mapped_column(JSON)


class ConnectorLogRow(Base):
    """Calls recorded by simulated connectors, so the interface can show them."""

    __tablename__ = "connector_log"

    seq: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    system: Mapped[str] = mapped_column(String(32))
    external_id: Mapped[str] = mapped_column(String(128), index=True)
    kind: Mapped[str] = mapped_column(String(32))
    payload: Mapped[dict] = mapped_column(JSON)
    time: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class InboxRow(Base):
    """A verified incoming ticket event, kept until it has been processed.

    status: pending (not processed yet, or waiting for a retry), done, failed
    (gave up after the retries; kept with its error for an operator). The payload
    is cleared once the ticket exists, since the ticket holds the same data.
    """

    __tablename__ = "inbox"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    system: Mapped[str] = mapped_column(String(32))
    external_id: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    payload: Mapped[dict] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(16), index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    def public(self) -> dict:
        return {
            "id": self.id,
            "system": self.system,
            "external_id": self.external_id,
            "status": self.status,
            "attempts": self.attempts,
            "error": self.last_error,
            "received_at": _utc(self.received_at).isoformat(),
            "updated_at": _utc(self.updated_at).isoformat(),
        }


class UserRow(Base):
    """A login account. The admin from the environment is not stored here."""

    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(64))
    username_key: Mapped[str] = mapped_column(String(64), unique=True, index=True)  # lower case
    password_hash: Mapped[str] = mapped_column(String(255))
    role: Mapped[str] = mapped_column(String(16))  # "admin" or "rep"
    staff_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    must_change_password: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    def public(self) -> dict:
        return {
            "id": self.id,
            "username": self.username,
            "role": self.role,
            "staff_id": self.staff_id,
            "active": self.active,
            "must_change_password": self.must_change_password,
            "created_at": _utc(self.created_at).isoformat(),
        }


def _utc(dt: datetime) -> datetime:
    return dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC)


class Tx:
    """One unit of work. Changes are committed when the `transaction()` block exits."""

    def __init__(self, session: Session):
        self.s = session

    # tickets
    @staticmethod
    def _ticket(row: TicketRow) -> Ticket:
        t = Ticket.model_validate(row.doc)
        t.sla_breached = t.sla_breached or bool(row.sla_breached)
        t._version = row.version
        return t

    def get(self, ticket_id: str) -> Ticket | None:
        row = self.s.get(TicketRow, ticket_id)
        return self._ticket(row) if row else None

    def get_by_external(self, external_id: str) -> Ticket | None:
        row = self.s.scalar(select(TicketRow).where(TicketRow.external_id == external_id))
        return self._ticket(row) if row else None

    def exists_external(self, external_id: str) -> bool:
        return (
            self.s.scalar(select(TicketRow.id).where(TicketRow.external_id == external_id))
            is not None
        )

    def exists(self, ticket_id: str) -> bool:
        return self.s.get(TicketRow, ticket_id) is not None

    def all(self) -> list[Ticket]:
        rows = self.s.scalars(select(TicketRow).order_by(TicketRow.created_at.desc(), TicketRow.id))
        return [self._ticket(r) for r in rows]

    def queue(self, resolved_limit: int) -> tuple[list[Ticket], int]:
        """Every ticket that is not Resolved, plus the `resolved_limit` most recent Resolved ones.

        Returns the tickets (newest first) and the total number of Resolved tickets.
        """
        order = (TicketRow.created_at.desc(), TicketRow.id)
        active = list(self.s.scalars(select(TicketRow).where(TicketRow.status != "Resolved").order_by(*order)))
        resolved = list(
            self.s.scalars(
                select(TicketRow).where(TicketRow.status == "Resolved").order_by(*order).limit(resolved_limit)
            )
        )
        total = self.s.scalar(select(func.count()).select_from(TicketRow).where(TicketRow.status == "Resolved")) or 0
        rows = sorted(active + resolved, key=lambda r: (-_utc(r.created_at).timestamp(), r.id))
        return [self._ticket(r) for r in rows], total

    def load_counts(self) -> dict[str, int]:
        """Active workload per person; see rules.routing.load_counts (the same rule in SQL)."""
        counts: dict[str, int] = {}
        owned = self.s.execute(
            select(TicketRow.owner, func.count()).where(TicketRow.status == "Open").group_by(TicketRow.owner)
        )
        for owner, n in owned:
            counts[owner] = counts.get(owner, 0) + n
        incoming = self.s.execute(
            select(TicketRow.pending_to, func.count())
            .where(
                TicketRow.pending_to.is_not(None),
                TicketRow.status != "Resolved",
                TicketRow.pending_to != TicketRow.owner,
            )
            .group_by(TicketRow.pending_to)
        )
        for to_id, n in incoming:
            counts[to_id] = counts.get(to_id, 0) + n
        return counts

    def owners(self) -> set[str]:
        return set(self.s.scalars(select(TicketRow.owner).distinct()))

    def sync_error_ids(self) -> list[str]:
        """Tickets whose last write-back to the ticketing system failed."""
        return list(self.s.scalars(select(TicketRow.id).where(TicketRow.sync_error.is_(True)).order_by(TicketRow.id)))

    def count(self) -> int:
        return self.s.scalar(select(func.count()).select_from(TicketRow)) or 0

    def save(self, ticket: Ticket) -> None:
        """Insert a new ticket, or update one loaded earlier, if nobody changed it since.

        Raises `StaleTicket` when the row's version moved on after `ticket` was
        loaded, either before this transaction or concurrently with it.
        """
        doc = ticket.model_dump(mode="json")
        row = self.s.get(TicketRow, ticket.id)
        if row is None:
            if ticket._version is not None:
                raise StaleTicket(ticket.id)  # deleted since it was loaded
            row = TicketRow(id=ticket.id)
            self.s.add(row)
        elif ticket._version is None or ticket._version != row.version:
            raise StaleTicket(ticket.id)
        row.external_id = ticket.external_id
        row.owner = ticket.owner
        row.status = ticket.status
        row.created_at = _utc(ticket.created_at)
        row.pending_to = ticket.pending.to_id if ticket.pending else None
        row.sync_error = ticket.sync_error is not None
        row.doc = doc
        if ticket.sla_breached and not row.sla_breached:
            row.sla_breached = True
        try:
            self.s.flush()
        except StaleDataError as exc:  # committed by someone else during this transaction
            raise StaleTicket(ticket.id) from exc
        ticket._version = row.version

    def mark_breached(self, ticket_ids: list[str]) -> None:
        """Record the sticky breach flag without touching the document or the version."""
        if ticket_ids:
            self.s.execute(
                update(TicketRow)
                .where(TicketRow.id.in_(ticket_ids))
                .values(sla_breached=True)
                .execution_options(synchronize_session=False)
            )

    def delete_all_tickets(self) -> None:
        self.s.execute(delete(TicketRow))
        self.s.execute(delete(ConnectorLogRow))
        self.s.execute(delete(InboxRow))

    # inbox of incoming ticket events
    def add_event(self, system: str, external_id: str, payload: dict, now: datetime) -> tuple[str, int]:
        """Record a verified event. Returns ("new" | "requeued" | "duplicate", event id).

        A redelivery of an event that failed earlier is queued again; any other
        repeat of a known external id is a duplicate. Two deliveries racing each
        other raise `IntegrityError` (unique external id) in the second one.
        """
        row = self.s.scalar(select(InboxRow).where(InboxRow.external_id == external_id))
        if row is not None:
            if row.status == "failed":
                row.status, row.attempts, row.payload, row.updated_at = "pending", 0, payload, _utc(now)
                self.s.flush()
                return "requeued", row.id
            return "duplicate", row.id
        row = InboxRow(
            system=system, external_id=external_id, payload=payload, status="pending",
            attempts=0, received_at=_utc(now), updated_at=_utc(now),
        )
        self.s.add(row)
        self.s.flush()  # IntegrityError when the same event was recorded concurrently
        return "new", row.id

    def event(self, event_id: int) -> InboxRow | None:
        return self.s.get(InboxRow, event_id)

    def pending_event_ids(self) -> list[int]:
        return list(self.s.scalars(select(InboxRow.id).where(InboxRow.status == "pending").order_by(InboxRow.id)))

    def record_attempt(self, event_id: int, error: str | None, now: datetime, give_up_after: int) -> InboxRow | None:
        """Count an attempt. No error: done (payload cleared). Error: pending, or failed after `give_up_after`."""
        row = self.s.get(InboxRow, event_id)
        if row is None:
            return None
        row.attempts += 1
        row.updated_at = _utc(now)
        if error is None:
            row.status, row.last_error, row.payload = "done", None, {}
        else:
            row.last_error = error[:1000]
            row.status = "failed" if row.attempts >= give_up_after else "pending"
        self.s.flush()
        return row

    def event_counts(self) -> dict[str, int]:
        rows = self.s.execute(select(InboxRow.status, func.count()).group_by(InboxRow.status))
        counts = {"pending": 0, "failed": 0}
        counts.update({status: n for status, n in rows if status in counts})
        return counts

    def failed_events(self, limit: int = 20) -> list[dict]:
        q = select(InboxRow).where(InboxRow.status == "failed").order_by(InboxRow.id.desc()).limit(limit)
        return [r.public() for r in self.s.scalars(q)]

    # database metadata
    def get_meta(self, key: str) -> str | None:
        row = self.s.get(MetaRow, key)
        return None if row is None else row.value

    def set_meta(self, key: str, value: str) -> None:
        row = self.s.get(MetaRow, key)
        if row is None:
            self.s.add(MetaRow(key=key, value=value))
        else:
            row.value = value
        self.s.flush()

    def has_setting(self, key: str) -> bool:
        return self.s.get(SettingRow, key) is not None

    def user_count(self) -> int:
        return self.s.scalar(select(func.count()).select_from(UserRow)) or 0

    # settings
    def get_setting(self, key: str, default: Any = None) -> Any:
        row = self.s.get(SettingRow, key)
        return default if row is None else row.value

    def set_setting(self, key: str, value: Any) -> None:
        row = self.s.get(SettingRow, key)
        if row is None:
            self.s.add(SettingRow(key=key, value=value))
        else:
            row.value = value
        self.s.flush()

    # user accounts
    def users(self) -> list[UserRow]:
        return list(self.s.scalars(select(UserRow).order_by(UserRow.username_key)))

    def user(self, user_id: int) -> UserRow | None:
        return self.s.get(UserRow, user_id)

    def user_by_name(self, username: str) -> UserRow | None:
        key = username.strip().lower()
        return self.s.scalar(select(UserRow).where(UserRow.username_key == key))

    def account_staff(self) -> set[str] | None:
        """Staff ids with an active rep account; None when no rep account exists (accounts not in use)."""
        rows = list(self.s.execute(select(UserRow.staff_id, UserRow.active).where(UserRow.role == "rep")))
        if not rows:
            return None
        return {sid for sid, active in rows if active and sid}

    def active_user_for_staff(self, staff_id: str, exclude: int | None = None) -> UserRow | None:
        q = select(UserRow).where(UserRow.staff_id == staff_id, UserRow.active.is_(True))
        if exclude is not None:
            q = q.where(UserRow.id != exclude)
        return self.s.scalars(q).first()

    def add_user(self, row: UserRow) -> UserRow:
        self.s.add(row)
        self.s.flush()
        return row

    def delete_user(self, row: UserRow) -> None:
        self.s.delete(row)
        self.s.flush()

    # connector log
    def log(self, system: str, external_id: str, kind: str, payload: dict, time: datetime) -> int:
        row = ConnectorLogRow(
            system=system, external_id=external_id, kind=kind, payload=payload, time=_utc(time)
        )
        self.s.add(row)
        self.s.flush()
        return row.seq

    def log_entries(self, system: str | None = None) -> list[dict]:
        q = select(ConnectorLogRow).order_by(ConnectorLogRow.seq)
        if system:
            q = q.where(ConnectorLogRow.system == system)
        return [
            {
                "seq": r.seq,
                "system": r.system,
                "external_id": r.external_id,
                "kind": r.kind,
                "payload": r.payload,
                "time": _utc(r.time).isoformat(),
            }
            for r in self.s.scalars(q)
        ]


class Store:
    def __init__(self, url: str):
        kwargs: dict[str, Any] = {"future": True}
        parsed = make_url(url)
        if parsed.get_backend_name() == "sqlite":
            kwargs["connect_args"] = {"check_same_thread": False}
            if parsed.database in (None, "", ":memory:"):
                kwargs["poolclass"] = StaticPool
            else:
                Path(parsed.database).parent.mkdir(parents=True, exist_ok=True)
        else:
            kwargs["pool_pre_ping"] = True
        self.engine = create_engine(url, **kwargs)
        self._sessions = sessionmaker(self.engine, expire_on_commit=False)

    def create_all(self) -> None:
        Base.metadata.create_all(self.engine)
        self._add_missing_columns()

    def _add_missing_columns(self) -> None:
        """Bring a database created by an earlier version up to the current ticket table."""
        present = {c["name"] for c in inspect(self.engine).get_columns(TicketRow.__tablename__)}
        missing = [(n, ddl) for n, ddl in _ADDED_TICKET_COLUMNS.items() if n not in present]
        if not missing:
            return
        with self.engine.begin() as conn:
            for name, ddl in missing:
                conn.execute(text(f"ALTER TABLE {TicketRow.__tablename__} ADD COLUMN {name} {ddl}"))
        if any(name in _DERIVED_COLUMNS for name, _ in missing):
            self._fill_derived_columns()

    def _fill_derived_columns(self) -> None:
        """Copy pending handoffs and write-back errors from the documents into their columns."""
        with self.transaction() as tx:
            for row in tx.s.scalars(select(TicketRow)):
                doc = row.doc or {}
                pending = doc.get("pending") or {}
                tx.s.execute(
                    update(TicketRow)
                    .where(TicketRow.id == row.id)
                    .values(pending_to=pending.get("to_id"), sync_error=doc.get("sync_error") is not None)
                    .execution_options(synchronize_session=False)
                )

    @contextmanager
    def transaction(self) -> Iterator[Tx]:
        with self._sessions() as session:
            with session.begin():
                yield Tx(session)

    def dispose(self) -> None:
        self.engine.dispose()
