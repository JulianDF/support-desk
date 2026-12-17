"""Protocols that every connector implements (spec section 6).

The Model protocol lives here too (not in support_desk/ai/base.py), so that the
service imports all of its collaborators from one place. Models are re-exported
by support_desk.models for IncomingTicket, Classification, DraftResult and
RecheckVerdict.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Protocol, runtime_checkable

from support_desk.models import (
    Account,
    Article,
    Classification,
    DraftResult,
    IncomingTicket,
    Passage,
    RecheckVerdict,
    SearchHit,
    TeamConfig,
    Ticket,
)

__all__ = [
    "IncomingTicket",
    "TicketingSystem",
    "CRM",
    "KnowledgeBase",
    "Model",
    "Classification",
    "DraftResult",
    "RecheckVerdict",
]


@runtime_checkable
class TicketingSystem(Protocol):
    name: str

    def verify_webhook(self, headers: Mapping[str, str], body: bytes) -> bool: ...

    def parse_webhook(self, body: bytes) -> IncomingTicket | None:
        """Return None when the event is ignored."""
        ...

    async def update_ticket(
        self,
        external_id: str,
        *,
        owner_external_id: str | None,
        inquiry: str,
        priority: str,
    ) -> None: ...

    async def add_private_note(self, external_id: str, text: str) -> str:
        """Return the id of the note."""
        ...


@runtime_checkable
class CRM(Protocol):
    name: str

    async def find_account(self, email: str) -> Account | None: ...


@runtime_checkable
class KnowledgeBase(Protocol):
    name: str

    async def search(self, query: str, limit: int = 5) -> list[SearchHit]: ...

    async def get_article(self, article_id: str) -> Article | None: ...


@runtime_checkable
class Model(Protocol):
    name: str

    async def classify(
        self, ticket_text: str, subject: str, team: TeamConfig
    ) -> Classification: ...

    async def draft(self, ticket: Ticket, hits: list[SearchHit]) -> DraftResult: ...

    async def recheck(self, claim: str, passage: Passage) -> RecheckVerdict: ...
