"""SQLAlchemy persistence. Works on Postgres (psycopg 3) and SQLite.

Tickets are stored as the full pydantic document (JSON) plus indexed scalar
columns used for lookups. Every use case runs inside one `transaction()`.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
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
    func,
    select,
)
from sqlalchemy.engine import make_url
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker
from sqlalchemy.pool import StaticPool

from support_desk.models import Ticket


class Base(DeclarativeBase):
    pass


class TicketRow(Base):
    __tablename__ = "tickets"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    external_id: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    owner: Mapped[str] = mapped_column(String(64), index=True)
    status: Mapped[str] = mapped_column(String(16), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    doc: Mapped[dict] = mapped_column(JSON)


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
    return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


class Tx:
    """One unit of work. Changes are committed when the `transaction()` block exits."""

    def __init__(self, session: Session):
        self.s = session

    # tickets
    def get(self, ticket_id: str) -> Ticket | None:
        row = self.s.get(TicketRow, ticket_id)
        return Ticket.model_validate(row.doc) if row else None

    def get_by_external(self, external_id: str) -> Ticket | None:
        row = self.s.scalar(select(TicketRow).where(TicketRow.external_id == external_id))
        return Ticket.model_validate(row.doc) if row else None

    def exists_external(self, external_id: str) -> bool:
        return (
            self.s.scalar(select(TicketRow.id).where(TicketRow.external_id == external_id))
            is not None
        )

    def exists(self, ticket_id: str) -> bool:
        return self.s.get(TicketRow, ticket_id) is not None

    def all(self) -> list[Ticket]:
        rows = self.s.scalars(select(TicketRow).order_by(TicketRow.created_at.desc(), TicketRow.id))
        return [Ticket.model_validate(r.doc) for r in rows]

    def load_counts(self) -> dict[str, int]:
        rows = self.s.execute(
            select(TicketRow.owner, func.count())
            .where(TicketRow.status != "Resolved")
            .group_by(TicketRow.owner)
        )
        return {owner: n for owner, n in rows}

    def count(self) -> int:
        return self.s.scalar(select(func.count()).select_from(TicketRow)) or 0

    def save(self, ticket: Ticket) -> None:
        doc = ticket.model_dump(mode="json")
        row = self.s.get(TicketRow, ticket.id)
        if row is None:
            row = TicketRow(id=ticket.id)
            self.s.add(row)
        row.external_id = ticket.external_id
        row.owner = ticket.owner
        row.status = ticket.status
        row.created_at = _utc(ticket.created_at)
        row.doc = doc
        self.s.flush()

    def delete_all_tickets(self) -> None:
        self.s.execute(delete(TicketRow))
        self.s.execute(delete(ConnectorLogRow))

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

    @contextmanager
    def transaction(self) -> Iterator[Tx]:
        with self._sessions() as session:
            with session.begin():
                yield Tx(session)

    def dispose(self) -> None:
        self.engine.dispose()
