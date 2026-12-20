"""Fakes implementing the connector protocols, for tests that use the neutral team."""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from support_desk.models import (
    Account,
    Article,
    Classification,
    DraftBlock,
    DraftResult,
    IncomingTicket,
    Passage,
    RecheckVerdict,
    SearchHit,
)

EXAMPLE_TEAM = Path(__file__).parent.parent / "config" / "team.example.yaml"
NOW = datetime(2026, 1, 12, 12, 0, tzinfo=ZoneInfo("UTC"))  # inside every example shift


class FixedClock:
    frozen = True

    def __init__(self, at: datetime = NOW):
        self.at = at

    def now(self) -> datetime:
        return self.at


class FakeTicketing:
    name = "fake"

    def __init__(self):
        self.updates: list[dict] = []
        self.notes: list[tuple[str, str]] = []
        self.fail_updates = False
        self.fail_notes = False

    def verify_webhook(self, headers, body: bytes) -> bool:
        return headers.get("x-test-signature") == "good"

    def parse_webhook(self, body: bytes) -> IncomingTicket | None:
        data = json.loads(body)
        if data.get("event") != "created":
            return None
        return IncomingTicket.model_validate(data["ticket"])

    async def update_ticket(self, external_id, *, owner_external_id, inquiry, priority):
        if self.fail_updates:
            raise RuntimeError("ticketing unavailable")
        self.updates.append(
            {"id": external_id, "owner": owner_external_id, "inquiry": inquiry, "priority": priority}
        )

    async def add_private_note(self, external_id: str, text: str) -> str:
        if self.fail_notes:
            raise RuntimeError("note rejected")
        self.notes.append((external_id, text))
        return f"note-{len(self.notes)}"

    async def list_notes(self, external_id: str) -> list[tuple[str, str]]:
        return [(f"note-{i}", text) for i, (eid, text) in enumerate(self.notes, start=1) if eid == external_id]


class FakeCRM:
    name = "fake-crm"

    def __init__(self, accounts: dict[str, Account] | None = None):
        self.accounts = accounts or {}

    async def find_account(self, email: str) -> Account | None:
        return self.accounts.get(email)


ARTICLE = Article(
    id="A-1",
    title="Reset an API key",
    passages=[
        Passage(heading="Where", text="Open Settings, then API keys."),
        Passage(heading="Rotate", text="Select Rotate to issue a new key; the old key stops at once."),
    ],
)


class FakeKB:
    name = "fake-kb"

    def __init__(self, hits: list[SearchHit] | None = None):
        self.hits = hits if hits is not None else [SearchHit(article=ARTICLE, passage=1, score=3)]

    async def search(self, query: str, limit: int = 5) -> list[SearchHit]:
        return self.hits[:limit]

    async def get_article(self, article_id: str) -> Article | None:
        return ARTICLE if article_id == ARTICLE.id else None


class FakeModel:
    name = "fake-model"

    def __init__(self, classification: Classification | None = None, blocks=None, fail=False):
        self.classification = classification or Classification(
            inquiry="Technical", skill="Integrations", priority="P2", language="English",
            confidence=92, reason="test",
        )
        self.blocks = (
            blocks
            if blocks is not None
            else [DraftBlock(text="Select Rotate to issue a new key.", article_id="A-1", passage=1)]
        )
        self.fail = fail
        self.draft_calls = 0

    async def classify(self, ticket_text, subject, team) -> Classification:
        if self.fail:
            raise RuntimeError("model down")
        return self.classification

    async def draft(self, ticket, hits) -> DraftResult:
        self.draft_calls += 1
        return DraftResult(blocks=[b.model_copy() for b in self.blocks], closing="Regards,\nTeam")

    async def recheck(self, claim, passage) -> RecheckVerdict:
        # Supported when every word of the claim appears in the passage: enough for the tests.
        words = lambda s: set(re.findall(r"\w+", s.lower()))  # noqa: E731
        if words(claim) <= words(passage.text):
            return RecheckVerdict(supported=True, note="The passage states this.")
        return RecheckVerdict(supported=False, note="The passage does not mention that.")


def map_ticketing_accounts(team, system: str = "fake") -> None:
    """Give every staff member an account id in the fake ticketing system ("acc-<staff id>")."""
    for s in team.staff:
        s.external_ids[system] = f"acc-{s.id}"


def incoming(external_id="EXT-1", **kw) -> IncomingTicket:
    data = dict(
        external_id=external_id,
        subject="API key leaked",
        body="We need to rotate our API key now.",
        customer_name="Pat Example",
        customer_email="pat@example.test",
    )
    data.update(kw)
    return IncomingTicket(**data)
