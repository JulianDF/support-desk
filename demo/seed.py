"""Load the demo fixtures (team, articles, accounts, tickets) from demo/data."""

from __future__ import annotations

import json
from datetime import datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

from support_desk.models import (
    Account,
    Article,
    DraftBlock,
    Message,
    Passage,
    SearchHit,
    TeamConfig,
    Ticket,
)
from support_desk.rules import sla
from support_desk.team import load_team as _load_team_file

DATA = Path(__file__).parent / "data"


def _json(name: str):
    return json.loads((DATA / name).read_text(encoding="utf-8"))


def load_snapshot() -> tuple[datetime, str]:
    """The frozen demo clock and its timezone."""
    snap = _json("snapshot.json")
    return datetime.fromisoformat(snap["now"]), snap["timezone"]


def load_team() -> TeamConfig:
    return _load_team_file(DATA / "team.yaml")




def load_articles() -> list[Article]:
    return [
        Article(
            id=a["id"],
            title=a["title"],
            section=a.get("section", ""),
            updated=a.get("updated", ""),
            passages=[Passage(**p) for p in a["passages"]],
        )
        for a in _json("articles.json")
    ]


def load_accounts() -> dict[str, Account]:
    """Accounts keyed by customer email."""
    return {email: Account(source="crm", **acc) for email, acc in _json("accounts.json").items()}


def _prepare(blocks: list[DraftBlock], articles: dict[str, Article], team: TeamConfig) -> list[DraftBlock]:
    """Give the authored drafts what a live draft gets: a copy of each source and the rule check."""
    from support_desk.service import prepare_blocks

    out = []
    for b in blocks:
        hit = (
            SearchHit(article=articles[b.article_id], passage=b.passage, score=1.0)
            if b.article_id in articles
            else None
        )
        prepared = prepare_blocks([b], [hit], team.commitment_words) if hit and b.passage is not None else []
        out.append(prepared[0] if prepared else b)
    return out


def seed_tickets(now: datetime | None = None) -> list[Ticket]:
    """Build the ten demo tickets.

    created_at is the snapshot date at the first message's HH:MM (team timezone),
    so deadlines derived against the snapshot clock match the deadlines stored in the demo fixtures.
    """
    snap_now, tzname = load_snapshot()
    tz = ZoneInfo(tzname)
    day = snap_now.astimezone(tz).date()
    team = load_team()
    accounts = load_accounts()
    clock = now or snap_now

    def at(hhmm: str) -> datetime:
        return datetime.combine(day, time.fromisoformat(hhmm), tzinfo=tz)

    articles = {a.id: a for a in load_articles()}
    tickets: list[Ticket] = []
    for raw in _json("tickets.json"):
        messages = [
            Message(sender=m["sender"], text=m["text"], time=at(m["time"])) for m in raw["messages"]
        ]
        ticket = Ticket(
            id=raw["id"],
            external_id=raw["external_id"],
            subject=raw["subject"],
            preview=raw["preview"],
            customer_name=raw["customer_name"],
            customer_email=raw["customer_email"],
            channel=raw["channel"],
            account=accounts.get(raw["customer_email"], Account(source="none")),
            inquiry=raw["inquiry"],
            skill=raw["skill"],
            language=raw["language"],
            tier=raw["tier"],
            priority=raw["priority"],
            status=raw["status"],
            owner=raw["owner"],
            confidence=raw.get("confidence"),
            needs_review=raw.get("needs_review", False),
            unsupported=raw.get("unsupported", False),
            created_at=messages[0].time,
            messages=messages,
            draft=_prepare([DraftBlock(**b) for b in raw.get("draft", [])], articles, team),
            closing=raw.get("closing", ""),
        )
        sla.refresh_breach(team, ticket, clock)
        tickets.append(ticket)
    return tickets

