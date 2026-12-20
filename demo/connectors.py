"""Simulated ticketing system, CRM, knowledge base and model for demo mode.

Everything is backed by demo/data and makes no network calls. Only
support_desk.wiring imports this module, and only in demo mode.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from datetime import datetime

from demo.seed import DATA, load_accounts, load_articles, seed_tickets
from support_desk.models import (
    Account,
    Article,
    Classification,
    DraftBlock,
    DraftResult,
    HistoryEvent,
    IncomingTicket,
    Passage,
    RecheckVerdict,
    SearchHit,
    TeamConfig,
    Ticket,
)
from support_desk.store import Store

STOP = set(
    """a an and are as at be but by can could do does for from has have how i if in is it its
    me my no not of on or our please so that the their them there they this to us was we were
    what when which who why will with would you your yes hi hello thanks thank team any some
    still just get got one two same also""".split()
)


def tokens(text: str) -> list[str]:
    words = re.findall(r"[a-z0-9_]+", text.lower())
    out = []
    for w in words:
        if w in STOP or len(w) < 3:
            continue
        # crude stemming so "retry", "retries" and "retrying" meet
        for suffix in ("ing", "ies", "es", "ed", "s"):
            if w.endswith(suffix) and len(w) - len(suffix) >= 4:
                w = w[: -len(suffix)]
                break
        out.append(w)
    return out


def load_samples() -> list[dict]:
    return json.loads((DATA / "samples.json").read_text(encoding="utf-8"))


class SimulatedTicketing:
    """Records field updates and private notes in the database so the UI can show them."""

    name = "demo"

    def __init__(self, store: Store, clock):
        self.store = store
        self.clock = clock

    def verify_webhook(self, headers: Mapping[str, str], body: bytes) -> bool:
        return True  # this simulated system only exists in demo mode

    def parse_webhook(self, body: bytes) -> IncomingTicket | None:
        data = json.loads(body or b"{}")
        if data.get("event", "ticket_created") != "ticket_created":
            return None
        return IncomingTicket.model_validate(data["ticket"] if "ticket" in data else data)

    async def update_ticket(
        self, external_id: str, *, owner_external_id: str | None, inquiry: str | None, priority: str | None
    ) -> None:
        with self.store.transaction() as tx:
            tx.log(
                self.name, external_id, "update",
                {"owner": owner_external_id, "inquiry": inquiry, "priority": priority},
                self.clock.now(),
            )

    async def add_private_note(self, external_id: str, text: str) -> str:
        with self.store.transaction() as tx:
            seq = tx.log(self.name, external_id, "private_note", {"text": text}, self.clock.now())
        return f"demo-note-{seq}"

    async def list_notes(self, external_id: str) -> list[tuple[str, str]]:
        with self.store.transaction() as tx:
            entries = tx.log_entries(self.name)
        return [
            (f"demo-note-{e['seq']}", (e["payload"] or {}).get("text", ""))
            for e in entries
            if e["external_id"] == external_id and e["kind"] == "private_note"
        ]


class SimulatedCRM:
    name = "demo-crm"

    def __init__(self) -> None:
        self.accounts = load_accounts()

    async def find_account(self, email: str) -> Account | None:
        return self.accounts.get((email or "").strip().lower())


class SimulatedKnowledgeBase:
    """Keyword overlap search over demo/data/articles.json."""

    name = "demo-kb"
    MIN_SCORE = 2.0

    def __init__(self) -> None:
        self.articles = {a.id: a for a in load_articles()}
        self._index = []
        for a in self.articles.values():
            for i, p in enumerate(a.passages):
                self._index.append((a, i, set(tokens(f"{a.title} {p.heading} {p.text}"))))

    async def search(self, query: str, limit: int = 5) -> list[SearchHit]:
        q = set(tokens(query))
        scored = []
        for article, i, words in self._index:
            score = float(len(q & words))
            if score >= self.MIN_SCORE:
                scored.append(SearchHit(article=article, passage=i, score=score))
        scored.sort(key=lambda h: (-h.score, h.article.id, h.passage))
        return scored[:limit]

    async def get_article(self, article_id: str) -> Article | None:
        return self.articles.get(article_id)


KEYWORDS = [
    # (inquiry, skill, words)
    ("Billing", "Billing", {"invoice", "charge", "charged", "refund", "billing", "payment", "vat", "receipt"}),
    ("Account access", "Identity & access", {"sso", "password", "login", "locked", "mfa", "2fa", "saml"}),
    ("Complaint", "Complaint", {"complaint", "unacceptable", "frustrat", "manager", "disappoint"}),
    ("Technical support", "API & webhooks", {"webhook", "api", "endpoint", "event", "signature", "504"}),
    ("Technical support", "Pipelines", {"pipeline", "run", "sync", "snowflake", "retry", "slow"}),
    ("Technical support", "Connectors", {"connector", "connection", "salesforce", "hubspot", "credential"}),
    ("Customer support", "Product guidance", {"invite", "teammate", "member", "role", "workspace"}),
]
LANGUAGES = [
    ("German", {"hallo", "bitte", "danke", "nicht", "unsere", "wir", "ich"}),
    ("Spanish", {"hola", "gracias", "por", "favor", "nuestro", "tenemos"}),
]


class SimulatedModel:
    """Authored answers for the seeded tickets; keyword rules for new ones."""

    name = "demo-model"

    def __init__(self, team: TeamConfig):
        self.team = team
        raw = json.loads((DATA / "tickets.json").read_text(encoding="utf-8"))
        self.authored = {t["id"]: t for t in raw}
        self.by_subject = {t["subject"]: t for t in raw}

    async def classify(self, ticket_text: str, subject: str, team: TeamConfig) -> Classification:
        authored = self.by_subject.get(subject)
        if authored:
            return Classification(
                inquiry=authored["inquiry"], skill=authored["skill"], priority=authored["priority"],
                language=authored["language"], confidence=authored.get("confidence") or 80,
                reason="Authored demo classification",
            )
        text = f"{subject} {ticket_text}".lower()
        words = set(re.findall(r"[a-z0-9]+", text))
        best, best_hits = ("Customer support", "Product guidance"), 0
        for inquiry, skill, keys in KEYWORDS:
            hits = sum(1 for k in keys if any(w.startswith(k) for w in words))
            if hits > best_hits:
                best, best_hits = (inquiry, skill), hits
        language = next((lang for lang, keys in LANGUAGES if len(words & keys) >= 2), "English")
        if re.search(r"\b(urgent|outage|down|asap|immediately|production)\b", text):
            priority = "P1"
        elif re.search(r"\b(fail|failed|error|twice|duplicate|blocked)\b", text):
            priority = "P2"
        else:
            priority = "P3"
        confidence = 60 if best_hits == 0 else min(95, 75 + 7 * best_hits)
        return Classification(
            inquiry=best[0], skill=best[1], priority=priority, language=language,
            confidence=confidence, reason="Keyword rules (demo)",
        )

    def _closing(self, ticket: Ticket) -> str:
        return f"Best,\n{self.team.get_staff(ticket.owner).first_name}"

    async def draft(self, ticket: Ticket, hits: list[SearchHit]) -> DraftResult:
        authored = self.authored.get(ticket.id)
        if authored is not None:
            blocks = [DraftBlock(**b) for b in authored.get("draft", [])]
            return DraftResult(
                blocks=blocks, closing=self._closing(ticket), unsupported=not blocks
            )
        if not hits:
            return DraftResult(blocks=[], unsupported=True)
        first = ticket.customer_name.split(" ")[0] if ticket.customer_name else "there"
        chosen, seen = [], set()
        for h in hits:
            if h.article.id in seen or h.score < 0.75 * hits[0].score:
                continue
            seen.add(h.article.id)
            chosen.append(h)
            if len(chosen) == 2:
                break
        blocks = []
        for n, h in enumerate(chosen):
            text = h.article.passages[h.passage].text
            if n == 0:
                text = f"Hi {first}, thanks for getting in touch. {text}"
            blocks.append(DraftBlock(text=text, article_id=h.article.id, passage=h.passage))
        return DraftResult(blocks=blocks, closing=self._closing(ticket))

    async def recheck(self, claim: str, passage: Passage) -> RecheckVerdict:
        c, p = set(tokens(claim)), set(tokens(passage.text))
        overlap = len(c & p) / max(1, len(c))
        return RecheckVerdict(
            supported=overlap >= 0.5,
            note=(
                f"Demo check: {round(overlap * 100)}% of the claim's key words appear in the "
                "quoted passage. Read the quote and confirm it yourself."
            ),
        )


def seed(store: Store, team: TeamConfig, now: datetime) -> int:
    """Replace every ticket with the demo tickets. Returns the number seeded."""
    from support_desk.service import assignment_reasons

    tickets = seed_tickets(now)
    with store.transaction() as tx:
        tx.delete_all_tickets()
        tx.set_setting("demo.sample_index", 0)
        for t in tickets:
            t.assigned_why = assignment_reasons(team, t, now)
            t.history.append(
                HistoryEvent(
                    type="assigned", actor="system", time=t.created_at,
                    text=f"Assigned to {team.get_staff(t.owner).name}", to_id=t.owner,
                )
            )
            tx.save(t)
    return len(tickets)


def next_external_id(store: Store) -> str:
    """The next demo ticket key after the highest seeded or simulated one."""
    with store.transaction() as tx:
        numbers = [
            int(m.group(1))
            for t in tx.all()
            if (m := re.fullmatch(r"NF-(\d+)", t.external_id))
        ]
    return f"NF-{max(numbers, default=2000) + 1}"


def next_sample(store: Store) -> dict:
    samples = load_samples()
    with store.transaction() as tx:
        i = int(tx.get_setting("demo.sample_index", 0) or 0)
        tx.set_setting("demo.sample_index", i + 1)
    return samples[i % len(samples)]
