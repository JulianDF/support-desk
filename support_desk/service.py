"""Intake pipeline and use cases (spec sections 5 and 7).

The service composes the pure rules with the connector protocols. Each use case
loads, changes and saves the ticket inside one store transaction; calls to
external systems happen outside the transaction, and their results are
recorded in a second, short one.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime

from support_desk.connectors.base import CRM, KnowledgeBase, Model, TicketingSystem
from support_desk.models import (
    Account,
    ApprovedReply,
    Article,
    Classification,
    DraftBlock,
    HistoryEvent,
    IncomingTicket,
    Message,
    RouteResult,
    RoutingFields,
    SearchHit,
    TeamConfig,
    Ticket,
)
from support_desk.rules import sla, workflow
from support_desk.rules.routing import route
from support_desk.rules.workflow import WorkflowError
from support_desk.store import Store, Tx
from support_desk.team import is_available

log = logging.getLogger(__name__)

SEARCH_LIMIT = 8


class TicketNotFound(LookupError):
    pass


class ActorRequired(WorkflowError):
    """Mutating calls need to know who the rep is working as."""


class Clock:  # structural type used for annotations only
    frozen: bool

    def now(self) -> datetime: ...


def _event(ticket: Ticket, type_: str, actor: str, now: datetime, text: str, **kw) -> None:
    ticket.history.append(HistoryEvent(type=type_, actor=actor, time=now, text=text, **kw))


def account_reason(account: Account, tier: str) -> str:
    if account.id:
        return f"Trusted account {account.id} · {tier}"
    return f"No account found in the CRM · default tier {tier}"


def assignment_reasons(team: TeamConfig, ticket: Ticket, now: datetime) -> list[str]:
    """Explain why the current owner fits the ticket, from the team file.

    Used for tickets that were not routed by this app (for example seeded ones).
    """
    owner = team.get_staff(ticket.owner)
    why = [account_reason(ticket.account, ticket.tier)]
    qualification = team.restricted.get(ticket.inquiry)
    if qualification and qualification in owner.qualifications:
        why.append(
            team.restricted_reasons.get(qualification)
            or f"Holds the {qualification} qualification"
        )
    elif ticket.inquiry in owner.inquiries and ticket.skill in owner.skills:
        why.append(f"Handles {ticket.inquiry} · {ticket.skill}")
    if ticket.language in owner.languages:
        why.append(f"{ticket.language} language match")
    if is_available(team, owner, now):
        why.append(f"On shift · {owner.shift}" if owner.shift else "On shift")
    return why


def default_closing(team: TeamConfig, owner_id: str) -> str:
    return f"Best,\n{team.get_staff(owner_id).first_name}"


def _safe_id(external_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "-", external_id).strip("-")[:60] or "ticket"


def _preview(text: str, limit: int = 140) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 1].rstrip() + "…"


@dataclass
class ClassifyOutcome:
    inquiry: str
    skill: str
    priority: str
    language: str
    confidence: int | None
    needs_review: bool
    reason: str


class Desk:
    """The support desk application service."""

    def __init__(
        self,
        team: TeamConfig,
        store: Store,
        clock: Clock,
        ticketing: TicketingSystem | None = None,
        crm: CRM | None = None,
        kb: KnowledgeBase | None = None,
        model: Model | None = None,
        demo: bool = False,
    ):
        self.team = team
        self.store = store
        self.clock = clock
        self.ticketing = ticketing
        self.crm = crm
        self.kb = kb
        self.model = model
        self.demo = demo

    # ------------------------------------------------------------------ reads

    def now(self) -> datetime:
        return self.clock.now()

    def view(self, ticket: Ticket, now: datetime | None = None) -> dict:
        now = now or self.now()
        data = ticket.model_dump(mode="json")
        target = self.team.sla_targets.get(ticket.tier, {}).get(ticket.priority)
        data["deadline_minutes"] = (
            sla.deadline_minutes(self.team, ticket, now) if target is not None else None
        )
        data["sla_target_minutes"] = target
        due = sla.due_at(self.team, ticket) if target is not None else None
        data["due_at"] = due.isoformat() if due else None
        data["note_pending"] = any(r.note_ref is None for r in ticket.approved)
        return data

    def list_tickets(self) -> list[Ticket]:
        """All tickets, with the sticky breach flag refreshed and saved when it flips."""
        now = self.now()
        with self.store.transaction() as tx:
            tickets = tx.all()
            for t in tickets:
                before = t.sla_breached
                if t.tier in self.team.sla_targets and t.status != "Resolved":
                    sla.refresh_breach(self.team, t, now)
                if t.sla_breached != before:
                    tx.save(t)
        return tickets

    def get_ticket(self, ticket_id: str) -> Ticket:
        with self.store.transaction() as tx:
            t = tx.get(ticket_id)
        if t is None:
            raise TicketNotFound(ticket_id)
        return t

    def load_counts(self) -> dict[str, int]:
        with self.store.transaction() as tx:
            return tx.load_counts()

    async def get_article(self, article_id: str) -> Article | None:
        if self.kb is None:
            return None
        return await self.kb.get_article(article_id)

    def capabilities(self) -> dict:
        return {
            "demo": self.demo,
            "model": self.model is not None,
            "ticketing": self.ticketing.name if self.ticketing else None,
            "crm": self.crm.name if self.crm else None,
            "kb": self.kb.name if self.kb else None,
        }

    # ---------------------------------------------------------------- helpers

    def _actor(self, actor: str | None) -> str:
        if not actor:
            raise ActorRequired("Choose who you are working as first.")
        try:
            self.team.get_staff(actor)
        except KeyError as exc:
            raise ActorRequired("Choose who you are working as first.") from exc
        return actor

    def _load(self, tx: Tx, ticket_id: str) -> Ticket:
        t = tx.get(ticket_id)
        if t is None:
            raise TicketNotFound(ticket_id)
        return t

    async def _mutate(
        self, ticket_id: str, actor: str | None, change: Callable[[Ticket, Tx, datetime], object]
    ) -> Ticket:
        """Load, change and save in one transaction; then write back if needed."""
        actor = self._actor(actor)
        now = self.now()
        with self.store.transaction() as tx:
            t = self._load(tx, ticket_id)
            before = (t.owner, t.inquiry, t.priority)
            change(t, tx, now)
            tx.save(t)
        if (t.owner, t.inquiry, t.priority) != before or t.sync_error:
            t = await self._write_back(t)
        return t

    async def _write_back(self, ticket: Ticket) -> Ticket:
        """Write owner, inquiry type and priority to the ticketing system. Never raises."""
        if self.ticketing is None:
            return ticket
        owner = self.team.get_staff(ticket.owner)
        owner_external = owner.external_ids.get(self.ticketing.name) or None
        error: str | None = None
        try:
            await self.ticketing.update_ticket(
                ticket.external_id,
                owner_external_id=owner_external,
                inquiry=ticket.inquiry,
                priority=ticket.priority,
            )
        except Exception as exc:  # any connector failure is recorded, never raised
            error = str(exc) or exc.__class__.__name__
            log.warning("Write-back failed for %s: %s", ticket.external_id, error)
        now = self.now()
        with self.store.transaction() as tx:
            t = self._load(tx, ticket.id)
            had_error = t.sync_error
            if error:
                t.sync_error = error
                _event(t, "sync", "system", now, f"Ticketing update failed, will retry on the next change: {error}")
            else:
                t.sync_error = None
                if had_error:
                    _event(t, "sync", "system", now, "Ticketing update succeeded after an earlier failure")
            if error or had_error:
                tx.save(t)
        return t

    # ----------------------------------------------------------------- intake

    async def _classify(self, incoming: IncomingTicket) -> ClassifyOutcome:
        team = self.team
        first_inquiry = next(iter(team.inquiry_types))
        default_priority = "P3" if "P3" in team.priorities else team.priorities[-1]
        language = incoming.language or "English"
        if self.model is None:
            return ClassifyOutcome(
                first_inquiry, team.default_skill(first_inquiry), default_priority, language,
                None, True, "No model configured · defaults applied, review needed",
            )
        try:
            c: Classification = await self.model.classify(incoming.body, incoming.subject, team)
        except Exception as exc:
            log.warning("Classification failed: %s", exc)
            return ClassifyOutcome(
                first_inquiry, team.default_skill(first_inquiry), default_priority, language,
                None, True, "AI suggestion unavailable · defaults applied, review needed",
            )
        review = False
        inquiry, skill, priority = c.inquiry, c.skill, c.priority
        if inquiry not in team.inquiry_types:
            inquiry, skill, review = first_inquiry, team.default_skill(first_inquiry), True
        elif skill not in team.inquiry_types[inquiry]:
            skill, review = team.default_skill(inquiry), True
        if priority not in team.priorities:
            priority, review = default_priority, True
        language = incoming.language or (c.language or "").strip() or "English"
        confidence = max(0, min(100, int(c.confidence)))
        if confidence < team.review_below_confidence:
            review = True
        reason = f"AI suggested {inquiry} · {skill} ({confidence}% confidence)"
        return ClassifyOutcome(inquiry, skill, priority, language, confidence, review, reason)

    def _new_id(self, tx: Tx, external_id: str) -> str:
        base = _safe_id(external_id)
        candidate, n = base, 2
        while tx.exists(candidate):
            candidate, n = f"{base}-{n}", n + 1
        return candidate

    async def ingest(self, incoming: IncomingTicket) -> Ticket | None:
        """Run the intake pipeline. Returns None for a duplicate external id."""
        with self.store.transaction() as tx:
            if tx.exists_external(incoming.external_id):
                return None
        now = self.now()
        created = incoming.created_at or now

        account: Account | None = None
        if self.crm is not None:
            try:
                account = await self.crm.find_account(incoming.customer_email)
            except Exception as exc:
                log.warning("CRM lookup failed: %s", exc)
        if account is None:
            account = Account(source="none")
        tier = account.tier if account.tier in self.team.tiers else self.team.default_tier

        c = await self._classify(incoming)
        fields = RoutingFields(inquiry=c.inquiry, skill=c.skill, language=c.language, tier=tier)

        with self.store.transaction() as tx:
            if tx.exists_external(incoming.external_id):
                return None
            result = route(self.team, tx.load_counts(), None, c.priority, fields, False, now)
            ticket = Ticket(
                id=self._new_id(tx, incoming.external_id),
                external_id=incoming.external_id,
                subject=incoming.subject,
                preview=_preview(incoming.body),
                customer_name=incoming.customer_name,
                customer_email=incoming.customer_email,
                channel=incoming.channel,
                account=account,
                inquiry=c.inquiry,
                skill=c.skill,
                language=c.language,
                tier=tier,
                priority=c.priority,
                owner=result.person.id,
                assigned_why=[account_reason(account, tier), c.reason, *result.why],
                confidence=c.confidence,
                needs_review=c.needs_review,
                created_at=created,
                messages=[Message(sender="customer", text=incoming.body, time=created)],
                closing=default_closing(self.team, result.person.id),
            )
            sla.refresh_breach(self.team, ticket, now)
            _event(
                ticket, "assigned", "system", now,
                f"Assigned to {result.person.name}" + (" (supervisor fallback)" if result.fallback else ""),
                to_id=result.person.id,
            )
            tx.save(ticket)

        ticket = await self._write_back(ticket)
        return await self._draft(ticket.id, actor="system", regenerate=False)

    async def _draft(self, ticket_id: str, actor: str, regenerate: bool) -> Ticket:
        """Step 6: search the knowledge base, draft, and keep only verified citations."""
        ticket = self.get_ticket(ticket_id)
        blocks: list[DraftBlock] = []
        closing = ""
        problem = ""
        if self.model is None:
            problem = "No model configured. Write the reply manually or hand off to a specialist."
        elif self.kb is None:
            problem = "No knowledge base configured. Write the reply manually or hand off to a specialist."
        else:
            try:
                text = "\n".join(m.text for m in ticket.messages if m.sender == "customer")
                hits = await self.kb.search(f"{ticket.subject}\n{text}", limit=SEARCH_LIMIT)
                result = await self.model.draft(ticket, hits)
                if not result.unsupported:
                    blocks = verify_citations(result.blocks, hits)
                closing = result.closing
            except Exception as exc:
                log.warning("Drafting failed for %s: %s", ticket.external_id, exc)
                problem = f"Draft unavailable: {exc or exc.__class__.__name__}"

        now = self.now()
        with self.store.transaction() as tx:
            t = self._load(tx, ticket_id)
            t.draft = blocks
            t.unsupported = not blocks
            if blocks:
                t.closing = closing.strip() or default_closing(self.team, t.owner)
                t.closing_edited = False
            elif not t.closing:
                t.closing = default_closing(self.team, t.owner)
            if regenerate:
                _event(t, "regenerated", actor, now, "Regenerated the draft" + (f": {problem}" if problem else ""))
            elif problem:
                _event(t, "draft", "system", now, problem)
            tx.save(t)
        return t

    # ------------------------------------------------------------- use cases

    def route_preview(
        self, ticket_id: str, fields: RoutingFields, specialist: bool
    ) -> RouteResult:
        now = self.now()
        with self.store.transaction() as tx:
            t = self._load(tx, ticket_id)
            load = tx.load_counts()
        return route(self.team, load, t.owner, t.priority, fields, specialist, now)

    async def request_handoff(
        self, ticket_id: str, fields: RoutingFields, specialist: bool, note: str, actor: str | None
    ) -> Ticket:
        self._check_fields(fields)

        def change(t: Ticket, tx: Tx, now: datetime) -> None:
            workflow.request_handoff(self.team, tx.load_counts(), t, fields, specialist, note, actor, now)

        return await self._mutate(ticket_id, actor, change)

    def _check_fields(self, fields: RoutingFields) -> None:
        if fields.inquiry not in self.team.inquiry_types:
            raise WorkflowError(f"Unknown inquiry type: {fields.inquiry}")
        if fields.skill not in self.team.inquiry_types[fields.inquiry]:
            raise WorkflowError(f"Unknown skill for {fields.inquiry}: {fields.skill}")
        if fields.tier not in self.team.tiers:
            raise WorkflowError(f"Unknown tier: {fields.tier}")

    async def accept_handoff(self, ticket_id: str, actor: str | None) -> Ticket:
        def change(t: Ticket, tx: Tx, now: datetime) -> None:
            why = list(t.pending.why) if t.pending else []
            workflow.accept_handoff(self.team, t, actor, now)
            # "Why assigned to me?" now explains the new owner: the routing reasons of the handoff.
            t.assigned_why = [account_reason(t.account, t.tier), *why]

        return await self._mutate(ticket_id, actor, change)

    async def cancel_handoff(self, ticket_id: str, actor: str | None) -> Ticket:
        return await self._mutate(
            ticket_id, actor, lambda t, tx, now: workflow.cancel_handoff(t, actor, now)
        )

    async def confirm_routing(self, ticket_id: str, actor: str | None) -> Ticket:
        return await self._mutate(
            ticket_id, actor, lambda t, tx, now: workflow.confirm_routing(t, actor, now)
        )

    async def confirm_priority(self, ticket_id: str, actor: str | None) -> Ticket:
        return await self._mutate(
            ticket_id, actor, lambda t, tx, now: workflow.confirm_priority(t, actor, now)
        )

    async def set_priority(self, ticket_id: str, priority: str, actor: str | None) -> Ticket:
        return await self._mutate(
            ticket_id, actor, lambda t, tx, now: workflow.set_priority(self.team, t, priority, actor, now)
        )

    async def resolve(self, ticket_id: str, actor: str | None) -> Ticket:
        return await self._mutate(ticket_id, actor, lambda t, tx, now: workflow.resolve(t, actor, now))

    async def reopen(self, ticket_id: str, actor: str | None) -> Ticket:
        return await self._mutate(ticket_id, actor, lambda t, tx, now: workflow.reopen(t, actor, now))

    async def save_draft(
        self,
        ticket_id: str,
        blocks: Iterable[tuple[int, str]],
        closing: str | None,
        manual: str | None,
        actor: str | None,
    ) -> Ticket:
        edits = list(blocks)

        def change(t: Ticket, tx: Tx, now: datetime) -> None:
            for index, text in edits:
                workflow.edit_block(t, index, text, actor)
            if closing is not None:
                workflow.edit_closing(t, closing, actor)
            if manual is not None:
                workflow.set_manual(t, manual, actor)
            if not edits and closing is None and manual is None:
                workflow._require_owner(t, actor, "Only the assigned representative can edit the reply.")

        return await self._mutate(ticket_id, actor, change)

    async def mark_checked(self, ticket_id: str, index: int, actor: str | None) -> Ticket:
        return await self._mutate(
            ticket_id, actor, lambda t, tx, now: workflow.mark_rechecked(t, index, actor)
        )

    async def recheck(self, ticket_id: str, index: int, actor: str | None) -> Ticket:
        """Ask the model for an advisory verdict. A person still confirms with mark_checked."""
        actor = self._actor(actor)
        t = self.get_ticket(ticket_id)
        if t.owner != actor:
            raise WorkflowError("Only the assigned representative can recheck sources.")
        if not 0 <= index < len(t.draft):
            raise WorkflowError("There is no such paragraph in the draft.")
        block = t.draft[index]
        if block.article_id is None or block.passage is None:
            raise WorkflowError("This paragraph has no source to check.")
        if self.model is None:
            raise WorkflowError(
                "No model is configured. Compare the claim with its source and confirm it yourself."
            )
        article = await self.get_article(block.article_id)
        if article is None or not 0 <= block.passage < len(article.passages):
            raise WorkflowError("The cited source could not be found.")
        try:
            verdict = await self.model.recheck(block.text, article.passages[block.passage])
            note = ("Looks supported: " if verdict.supported else "May not be supported: ") + verdict.note
        except Exception as exc:
            note = f"Advisory check unavailable: {exc or exc.__class__.__name__}"
        text = block.text

        def change(t: Ticket, tx: Tx, now: datetime) -> None:
            if index < len(t.draft) and t.draft[index].text == text:
                t.draft[index].recheck_note = note

        return await self._mutate(ticket_id, actor, change)

    async def regenerate(self, ticket_id: str, actor: str | None) -> Ticket:
        """Explicit, owner only. Replaces the draft (human edits are replaced on purpose)."""
        actor = self._actor(actor)
        t = self.get_ticket(ticket_id)
        workflow._require_owner(t, actor, "Only the assigned representative can regenerate the draft.")
        if t.status == "Resolved":
            raise WorkflowError("This ticket is resolved. Reopen it to reply.")
        return await self._draft(ticket_id, actor=actor, regenerate=True)

    async def _articles_for(self, ticket: Ticket) -> dict[str, Article]:
        out: dict[str, Article] = {}
        for b in ticket.draft:
            if b.article_id and b.article_id not in out:
                try:
                    article = await self.get_article(b.article_id)
                except Exception as exc:
                    log.warning("Article lookup failed: %s", exc)
                    article = None
                if article is not None:
                    out[b.article_id] = article
        return out

    async def approve(self, ticket_id: str, actor: str | None) -> Ticket:
        """Approve the reply, then save it as a private note in the ticketing system."""
        actor = self._actor(actor)
        articles = await self._articles_for(self.get_ticket(ticket_id))
        now = self.now()
        with self.store.transaction() as tx:
            t = self._load(tx, ticket_id)
            workflow.approve(t, actor, now, articles)
            tx.save(t)
        return await self._write_note(ticket_id, len(t.approved) - 1)

    async def retry_note(self, ticket_id: str, actor: str | None) -> Ticket:
        actor = self._actor(actor)
        t = self.get_ticket(ticket_id)
        pending = [i for i, r in enumerate(t.approved) if r.note_ref is None]
        if not pending:
            raise WorkflowError("There is no internal note to retry.")
        if actor not in (t.owner, *(t.approved[i].actor for i in pending)):
            raise WorkflowError("Only the assigned representative can retry the internal note.")
        for i in pending:
            t = await self._write_note(ticket_id, i)
        return t

    async def _write_note(self, ticket_id: str, index: int) -> Ticket:
        t = self.get_ticket(ticket_id)
        reply = t.approved[index]
        note_ref: str | None = None
        error: str | None = None
        if self.ticketing is None:
            error = "No ticketing system is configured."
        else:
            try:
                note_ref = await self.ticketing.add_private_note(
                    t.external_id, format_note(self.team, reply)
                )
            except Exception as exc:
                error = str(exc) or exc.__class__.__name__
                log.warning("Private note failed for %s: %s", t.external_id, error)
        now = self.now()
        with self.store.transaction() as tx:
            t = self._load(tx, ticket_id)
            r = t.approved[index]
            if error:
                r.note_error = error
                _event(t, "note", "system", now, f"Internal note failed, retry when ready: {error}")
            else:
                r.note_ref, r.note_error = note_ref, None
                _event(t, "note", "system", now, "Saved as an internal note on the ticket")
            tx.save(t)
        if t.sync_error:
            t = await self._write_back(t)
        return t


def verify_citations(blocks: Iterable[DraftBlock], hits: Iterable[SearchHit]) -> list[DraftBlock]:
    """Keep only blocks that cite a passage among the search hits."""
    allowed = {(h.article.id, h.passage) for h in hits}
    kept = []
    for b in blocks:
        if b.article_id is None or b.passage is None or not b.text.strip():
            continue
        if (b.article_id, b.passage) not in allowed:
            continue
        kept.append(DraftBlock(text=b.text.strip(), article_id=b.article_id, passage=b.passage))
    return kept


def _local_time(team: TeamConfig, when: datetime) -> str:
    from zoneinfo import ZoneInfo

    return when.astimezone(ZoneInfo(team.timezone)).strftime("%Y-%m-%d %H:%M ") + team.timezone


def format_note(team: TeamConfig, reply: ApprovedReply) -> str:
    """The private note: the approved body with numbered markers, then the sources."""
    try:
        name = team.get_staff(reply.actor).name
    except KeyError:
        name = reply.actor
    numbers: dict[tuple, int] = {}
    for s in reply.sources:
        numbers.setdefault((s["article_id"], s["passage"]), len(numbers) + 1)
    marks = {s["approved_text"].strip(): numbers[(s["article_id"], s["passage"])] for s in reply.sources}
    paragraphs = []
    for p in reply.body.split("\n\n"):
        n = marks.get(p.strip())
        paragraphs.append(f"{p} [{n}]" if n else p)
    lines = [
        f"Reply approved by {name} on {_local_time(team, reply.time)}. "
        "Not sent to the customer: send it from this ticket.",
        "",
        "\n\n".join(paragraphs),
    ]
    if numbers:
        lines += ["", "Sources"]
        seen = set()
        for s in reply.sources:
            key = (s["article_id"], s["passage"])
            if key in seen:
                continue
            seen.add(key)
            title = s.get("title") or s["article_id"]
            lines.append(f"[{numbers[key]}] {title} ({s['article_id']}, passage {int(s['passage']) + 1})")
            if s.get("quote"):
                lines.append(f'    "{s["quote"]}"')
    return "\n".join(lines)
