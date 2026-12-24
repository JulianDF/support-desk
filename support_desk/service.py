"""Intake pipeline and use cases (spec sections 5 and 7).

The service composes the pure rules with the connector protocols. Each use case
loads, changes and saves the ticket inside one store transaction; calls to
external systems happen outside the transaction, and their results are
recorded in a second, short one. Saves are optimistic (see store.py): when a
concurrent change wins, the load-change-save is run again on the fresh ticket,
so the workflow rules are checked against the latest state. Read paths never
save ticket documents.
"""

from __future__ import annotations

import asyncio
import logging
import re
import unicodedata
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from support_desk.ai.providers import ModelError
from support_desk.connectors.base import CRM, KnowledgeBase, Model, TicketingSystem
from support_desk.connectors.errors import ConnectorError
from support_desk.connectors.kb_folder import cap_query
from support_desk.models import (
    Account,
    ApprovedReply,
    Article,
    Classification,
    DraftBlock,
    HistoryEvent,
    IncomingTicket,
    Message,
    Passage,
    RouteResult,
    RoutingFields,
    SearchHit,
    TeamConfig,
    Ticket,
)
from support_desk.rules import sla, support_check, workflow
from support_desk.rules.routing import escalation_rule, route
from support_desk.rules.workflow import WorkflowError
from support_desk.store import StaleTicket, Store, Tx
from support_desk.team import is_available

log = logging.getLogger(__name__)

SEARCH_LIMIT = 8  # passages sent to the drafting model
SEARCH_FETCH = SEARCH_LIMIT * 3  # passages asked for: internal articles, with several each, are dropped from these
SAVE_ATTEMPTS = 3  # load-change-save attempts before a concurrent change is reported as 409
CRM_RETRY_DELAYS = (1.0, 4.0)  # seconds between further CRM lookups when one fails during intake
PENDING_REASON = "AI suggestion and account lookup pending · routed on defaults"
SUPPORT_CHECK_TIMEOUT = 45.0  # seconds for the AI support check of a whole draft (one model call)
NOTE_LEASE = timedelta(minutes=2)  # an internal-note write in flight blocks retries for this long
NOTE_MARKER = "Approval reference: "
RESOLVED_LIMIT = 200  # resolved tickets returned by the state poll (the most recent)
_UNSET = object()


def error_category(exc: BaseException) -> str:
    """A short, safe description of a failure for reps. The detail goes to the log only."""
    if isinstance(exc, ConnectorError):
        parts = [exc.system or "connector"]
        if exc.status is not None:
            parts.append(f"HTTP {exc.status}")
        return ", ".join(parts)
    if isinstance(exc, ModelError):
        return "model error"
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return "timeout"
    return "unexpected error"


class TicketNotFound(LookupError):
    pass


class InvalidField(WorkflowError):
    """A routing value the team file does not define (the API answers 422)."""


class ActorRequired(WorkflowError):
    """Mutating calls need to know who the rep is working as."""


class Clock:  # structural type used for annotations only
    frozen: bool

    def now(self) -> datetime: ...


def _event(ticket: Ticket, type_: str, actor: str, now: datetime, text: str, **kw) -> None:
    ticket.history.append(HistoryEvent(type=type_, actor=actor, time=now, text=text, **kw))


def account_reason(account: Account, tier: str) -> str:
    if account.id:
        if account.tier and account.tier.strip().casefold() != tier.casefold():
            return f"Trusted account {account.id} · CRM tier {account.tier!r} is not a team tier, default tier {tier}"
        return f"Trusted account {account.id} · {tier}"
    if account.source == "pending":
        return f"Account lookup pending · default tier {tier} for now"
    if account.source == "unavailable":
        return f"CRM unavailable · account not checked, default tier {tier}"
    return f"No account found in the CRM · default tier {tier}"


def assignment_reasons(team: TeamConfig, ticket: Ticket, now: datetime) -> list[str]:
    """Explain why the current owner fits the ticket, from the team file.

    Used for tickets that were not routed by this app (for example seeded ones).
    """
    why = [account_reason(ticket.account, ticket.tier)]
    owner = team.find_staff(ticket.owner)
    if owner is None:
        return [*why, "The owner is no longer in the team file"]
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


SUPERVISOR = " · a supervisor can reassign it"


def attention_reasons(team: TeamConfig, ticket: Ticket, active: set[str] | None) -> list[dict]:
    """Why a supervisor should look at this ticket ({code, text}); empty when nothing is wrong.

    Worked out from the ticket and the team file on every read, so a reason goes away by
    itself once the cause is fixed (for example after a reassignment). Tickets are never
    re-routed silently: the ticket is flagged and a person decides. `active` is the set of
    staff ids with an active login account, or None when accounts are not in use.
    """
    if ticket.status == "Resolved":
        return []
    out: list[dict] = []

    def add(code: str, text: str) -> None:
        out.append({"code": code, "text": text})

    owner = team.find_staff(ticket.owner)
    if owner is None:
        add("owner_removed", f"The owner ({ticket.owner}) is no longer in the team file" + SUPERVISOR)
    else:
        if not owner.available:
            add("owner_unavailable", f"{owner.name} is marked unavailable in the team file" + SUPERVISOR)
        if active is not None and owner.id not in active:
            add("owner_no_account", f"{owner.name} has no active login account, so cannot work on it" + SUPERVISOR)
        if ticket.assigned_fallback:
            add(
                "fallback",
                f"Assigned to {owner.name} as the supervisor fallback because nobody eligible was available"
                " · reassign it when a qualified rep is on shift",
            )
        qualification = team.restricted.get(ticket.inquiry)
        if qualification and qualification not in owner.qualifications:
            add(
                "unqualified",
                f"{owner.name} does not hold the {qualification} qualification for {ticket.inquiry} and cannot "
                "approve the reply · hand it off or have a supervisor reassign it",
            )
        elif not qualification and escalation_rule(team, ticket.tier, ticket.priority) and not owner.on_call:
            add(
                "escalation",
                f"{ticket.tier} {ticket.priority} needs an on-call owner and {owner.name} is not on call"
                " · find an on-call rep",
            )
    crm_tier = team.match_tier(ticket.account.tier) if ticket.account.id else None
    targets = team.sla_targets
    if (
        crm_tier and ticket.tier != crm_tier and not ticket.tier_reviewed_by
        and ticket.tier in targets and targets[ticket.tier][ticket.priority] > targets[crm_tier][ticket.priority]
    ):
        add(
            "tier_lowered",
            f"Plan changed to {ticket.tier}, below the CRM account's {crm_tier}, which loosens the response "
            "target · a supervisor reviews the change",
        )
    return out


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
    review_reasons: list[str] = field(default_factory=list)
    fallback: bool = False  # no AI suggestion: defaults applied


@dataclass
class AccountOutcome:
    account: Account
    tier: str
    review_reasons: list[str] = field(default_factory=list)


def _normalise(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def restricted_indicators(team: TeamConfig, subject: str, body: str) -> dict[str, str]:
    """Restricted inquiry type -> the first configured keyword found in the ticket text."""
    if not team.restricted_keywords:
        return {}
    text = _normalise(f"{subject}\n{body}")
    found: dict[str, str] = {}
    for inquiry, words in team.restricted_keywords.items():
        for word in words:
            if re.search(r"(?<!\w)" + re.escape(_normalise(word)) + r"(?!\w)", text):
                found[inquiry] = word
                break
    return found


def _human_acted(ticket: Ticket) -> bool:
    """A person has acted on the ticket (some edits, such as reply text, leave no history event)."""
    return (
        any(e.actor != "system" for e in ticket.history)
        or bool(ticket.manual.strip() or ticket.draft or ticket.approved)
        or ticket.closing_edited
        or ticket.status != "Open"
    )


def _routing_locked(ticket: Ticket) -> bool:
    """A person confirmed or changed the routing; intake results must not overwrite it."""
    return ticket.routing_confirmed or ticket.pending is not None or ticket.reassigned_by is not None


def sync_values(ticket: Ticket) -> tuple[str, str | None, str | None]:
    """Owner, inquiry type and priority as they may be written to the ticketing system.

    None = held back until a rep confirms it: the inquiry when no AI suggestion was
    available (M6), the priority when the suggestion was flagged for review or no
    suggestion was available.
    """
    inquiry = None if ticket.hold_inquiry and not ticket.routing_confirmed else ticket.inquiry
    priority = None if ticket.hold_priority and not ticket.priority_confirmed else ticket.priority
    return ticket.owner, inquiry, priority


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
        crm_retry_delays: Iterable[float] = CRM_RETRY_DELAYS,
    ):
        self.team = team
        self.store = store
        self.clock = clock
        self.ticketing = ticketing
        self.crm = crm
        self.kb = kb
        self.model = model
        self.demo = demo
        self.crm_retry_delays = tuple(crm_retry_delays)
        # Called with a ticket id after a failed write-back (the intake worker schedules a retry).
        self.on_sync_error: Callable[[str], None] | None = None
        self._sync_locks: dict[str, asyncio.Lock] = {}  # write-backs run one at a time per ticket

    # ------------------------------------------------------------------ reads

    def now(self) -> datetime:
        return self.clock.now()

    def active_staff(self) -> set[str] | None:
        """Staff ids with an active login account; None when accounts are not in use.

        Demo mode has no such limit (the admin works as anyone), and neither does a desk
        with no rep accounts at all.
        """
        if self.demo:
            return None
        with self.store.transaction() as tx:
            return tx.account_staff()

    def sync_warning(self, ticket: Ticket) -> str | None:
        """Why the assignee in the ticketing system cannot follow the owner, if it cannot."""
        if self.ticketing is None or self.demo or ticket.status == "Resolved":
            return None
        owner = self.team.find_staff(ticket.owner)
        if owner is not None and owner.external_ids.get(self.ticketing.name):
            return None
        who = owner.name if owner else ticket.owner
        return (
            f"{who} has no {self.ticketing.name} account id in the team file (external_ids), so the assignee "
            f"in {self.ticketing.name} is not updated and still shows the previous assignee."
        )

    def view(self, ticket: Ticket, now: datetime | None = None, active: object = _UNSET) -> dict:
        now = now or self.now()
        if active is _UNSET:
            active = self.active_staff()
        data = ticket.model_dump(mode="json")
        target = self.team.sla_targets.get(ticket.tier, {}).get(ticket.priority)
        data["sla_target_minutes"] = target
        if target is None or ticket.status == "Resolved":
            data["deadline_minutes"] = data["due_at"] = None  # no clock to show
        else:
            data["deadline_minutes"] = sla.deadline_minutes(self.team, ticket, now)
            due = sla.due_at(self.team, ticket)
            data["due_at"] = due.isoformat() if due else None
        # Answered within the first-response target (None while unanswered or without a target).
        data["sla_met"] = (
            None if ticket.first_response_at is None or data["deadline_minutes"] is None
            else data["deadline_minutes"] >= 0
        )
        data["note_pending"] = any(r.note_ref is None for r in ticket.approved)
        data["attention"] = attention_reasons(self.team, ticket, active)
        data["sync_warning"] = self.sync_warning(ticket)
        return data

    def views(self, tickets: Iterable[Ticket], now: datetime | None = None) -> list[dict]:
        now = now or self.now()
        active = self.active_staff()
        return [self.view(t, now, active) for t in tickets]

    def _refresh_breaches(self, tx: Tx, tickets: Iterable[Ticket], now: datetime) -> None:
        """Record new breaches with a targeted update of the flag alone, never by saving the
        ticket, so a read cannot overwrite a concurrent change. Resolved and answered tickets
        are skipped: their clock has stopped (a breach is recorded at approval)."""
        breached = []
        for t in tickets:
            if (
                t.sla_breached or t.status == "Resolved" or t.first_response_at is not None
                or t.tier not in self.team.sla_targets
            ):
                continue
            if sla.refresh_breach(self.team, t, now):
                breached.append(t.id)
        tx.mark_breached(breached)

    def list_tickets(self) -> list[Ticket]:
        """All tickets, with the sticky breach flag refreshed."""
        now = self.now()
        with self.store.transaction() as tx:
            tickets = tx.all()
            self._refresh_breaches(tx, tickets, now)
        return tickets

    def queue(self, resolved_limit: int = RESOLVED_LIMIT) -> tuple[list[Ticket], int]:
        """What the state poll shows: every unresolved ticket and the most recent resolved ones.

        Returns the tickets and the total number of resolved tickets.
        """
        now = self.now()
        with self.store.transaction() as tx:
            tickets, resolved_total = tx.queue(resolved_limit)
            self._refresh_breaches(tx, tickets, now)
        return tickets, resolved_total

    def owner_ids(self) -> set[str]:
        with self.store.transaction() as tx:
            return tx.owners()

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

    def _active(self, tx: Tx) -> set[str] | None:
        """active_staff() inside an open transaction."""
        return None if self.demo else tx.account_staff()

    def _load(self, tx: Tx, ticket_id: str) -> Ticket:
        t = tx.get(ticket_id)
        if t is None:
            raise TicketNotFound(ticket_id)
        return t

    def _update(self, ticket_id: str, change: Callable[[Ticket, Tx], object]) -> Ticket:
        """Load, change and save one ticket in one transaction.

        `change` returns False to skip the save. On a concurrent change the whole
        step runs again on a fresh load (it is a pure function of the ticket, so
        that is safe); after SAVE_ATTEMPTS the StaleTicket error reaches the caller.
        """
        for attempt in range(1, SAVE_ATTEMPTS + 1):
            try:
                with self.store.transaction() as tx:
                    t = self._load(tx, ticket_id)
                    if change(t, tx) is not False:
                        tx.save(t)
                return t
            except StaleTicket:
                if attempt == SAVE_ATTEMPTS:
                    raise
                log.info("Concurrent change to %s, retrying (%d)", ticket_id, attempt)
        raise AssertionError("unreachable")

    async def _mutate(
        self, ticket_id: str, actor: str | None, change: Callable[[Ticket, Tx, datetime], object]
    ) -> Ticket:
        """Load, change and save in one transaction; then write back if needed."""
        actor = self._actor(actor)
        now = self.now()
        t = self._update(ticket_id, lambda t, tx: change(t, tx, now))
        if t.sync_error or self._sync_changes(t):
            t = await self._write_back(t)
        return t

    def _sync_changes(self, ticket: Ticket) -> dict[str, str]:
        """Fields to write to the ticketing system: the values that may be written (see
        `sync_values`) and differ from what was last written successfully."""
        if self.ticketing is None:
            return {}
        owner_id, inquiry, priority = sync_values(ticket)
        owner = self.team.find_staff(owner_id)
        desired = {
            "owner": (owner.external_ids.get(self.ticketing.name) or None) if owner else None,
            "inquiry": inquiry,
            "priority": priority,
        }
        return {k: v for k, v in desired.items() if v is not None and ticket.synced.get(k) != v}

    def _sync_lock(self, ticket_id: str) -> asyncio.Lock:
        lock = self._sync_locks.get(ticket_id)
        if lock is None:
            lock = self._sync_locks[ticket_id] = asyncio.Lock()
        return lock

    async def _write_back(self, ticket: Ticket) -> Ticket:
        """Write the changed owner, inquiry type and priority to the ticketing system. Never raises.

        Only fields that differ from the values last written are sent, so a field a person
        changed in the ticketing system is left alone unless the app changes it too. Values
        a rep has not confirmed yet are held back (see `sync_values`). Write-backs for one
        ticket run one at a time, each from a fresh load, so an older state can never be
        written after a newer one. A failure is recorded and, when a retry worker is
        attached (`on_sync_error`), retried in the background.
        """
        if self.ticketing is None:
            return ticket
        async with self._sync_lock(ticket.id):
            try:
                ticket = self.get_ticket(ticket.id)
            except TicketNotFound:
                return ticket
            changes = self._sync_changes(ticket)
            if not changes and not ticket.sync_error:
                return ticket
            error: str | None = None
            if changes:
                try:
                    await self.ticketing.update_ticket(
                        ticket.external_id,
                        owner_external_id=changes.get("owner"),
                        inquiry=changes.get("inquiry"),
                        priority=changes.get("priority"),
                    )
                except Exception as exc:  # any connector failure is recorded, never raised
                    log.warning("Write-back failed for %s: %s", ticket.external_id, str(exc) or exc.__class__.__name__)
                    error = f"Ticketing update failed ({error_category(exc)}); details are in the server log"
            now = self.now()

            def record(t: Ticket, tx: Tx) -> bool:
                had_error = t.sync_error
                if error:
                    t.sync_error = error
                    if not had_error:
                        _event(
                            t, "sync", "system", now, f"{error}. It is retried automatically and on the next change."
                        )
                    return True
                t.synced.update(changes)
                t.sync_error = None
                if had_error:
                    _event(t, "sync", "system", now, "Ticketing update succeeded after an earlier failure")
                return True

            ticket = self._update(ticket.id, record)
        if error and self.on_sync_error is not None:
            self.on_sync_error(ticket.id)
        return ticket

    async def retry_sync(self, ticket_id: str) -> bool:
        """Retry a failed write-back (the background worker). True when nothing is left to retry."""
        try:
            t = self.get_ticket(ticket_id)
        except TicketNotFound:
            return True
        if not t.sync_error:
            return True
        t = await self._write_back(t)
        return t.sync_error is None

    # ----------------------------------------------------------------- intake

    def _defaults(self) -> tuple[str, str, str]:
        team = self.team
        first_inquiry = next(iter(team.inquiry_types))
        default_priority = "P3" if "P3" in team.priorities else team.priorities[-1]
        return first_inquiry, team.default_skill(first_inquiry), default_priority

    async def _classify(self, incoming: IncomingTicket) -> ClassifyOutcome:
        """Ask the model for a suggestion and decide whether a rep must review it.

        The ticket text is untrusted and can steer the model, so the review flag
        never depends on the model's own confidence alone: the top priority, a
        restricted inquiry type, a restricted type's keywords in the text with
        another type suggested, and an unknown language all force a review.
        """
        team = self.team
        first_inquiry, first_skill, default_priority = self._defaults()
        language = incoming.language or team.default_language
        indicators = restricted_indicators(team, incoming.subject, incoming.body)
        if self.model is None or (c := await self._suggest(incoming)) is None:
            reason = (
                "No model configured · defaults applied, review needed" if self.model is None
                else "AI suggestion unavailable · defaults applied, review needed"
            )
            flags = [reason] + [
                f"The ticket mentions \u201c{word}\u201d, which indicates {inquiry} (restricted)"
                for inquiry, word in indicators.items()
            ]
            return ClassifyOutcome(
                first_inquiry, first_skill, default_priority, language, None, True, reason, flags, fallback=True
            )
        flags: list[str] = []
        inquiry, skill, priority = c.inquiry, c.skill, c.priority
        if inquiry not in team.inquiry_types:
            flags.append(f"AI suggested an unknown inquiry type · {first_inquiry} applied")
            inquiry, skill = first_inquiry, first_skill
        elif skill not in team.inquiry_types[inquiry]:
            flags.append(f"AI suggested a skill outside {inquiry} · default skill applied")
            skill = team.default_skill(inquiry)
        if priority not in team.priorities:
            flags.append(f"AI suggested an unknown priority · {default_priority} applied")
            priority = default_priority
        if priority == team.priorities[0]:
            flags.append(
                f"{priority} is the most urgent priority · a rep confirms it before it is written to the ticket"
            )
        if inquiry in team.restricted:
            flags.append(f"{inquiry} is a restricted inquiry type · a rep confirms the suggestion")
        for other, word in indicators.items():
            if other != inquiry:
                flags.append(
                    f"The ticket mentions \u201c{word}\u201d, which indicates {other} (restricted), "
                    f"but the AI suggested {inquiry}"
                )
        if not incoming.language:
            matched = team.match_language(c.language)
            if matched is None:
                flags.append(
                    f"AI suggested a language nobody on the team covers ({_preview(c.language or '-', 40)}) · "
                    f"{language} applied"
                )
            else:
                language = matched
        confidence = max(0, min(100, int(c.confidence)))
        if confidence < team.review_below_confidence:
            flags.append(f"AI confidence {confidence}% is below {team.review_below_confidence}%")
        reason = f"AI suggested {inquiry} · {skill} ({confidence}% confidence)"
        return ClassifyOutcome(inquiry, skill, priority, language, confidence, bool(flags), reason, flags)

    async def _suggest(self, incoming: IncomingTicket) -> Classification | None:
        try:
            return await self.model.classify(incoming.body, incoming.subject, self.team)
        except Exception as exc:
            log.warning("Classification failed: %s", exc)
            return None

    async def _lookup_account(self, email: str) -> AccountOutcome:
        """Trusted account details. A CRM failure is not "no account": it is flagged for review."""
        team = self.team
        if self.crm is None:
            return AccountOutcome(Account(source="none"), team.default_tier)
        account: Account | None = None
        error = ""
        for delay in (0.0, *self.crm_retry_delays):
            if delay:
                await asyncio.sleep(delay)
            try:
                account = await self.crm.find_account(email)
                error = ""
                break
            except Exception as exc:
                error = error_category(exc)
                log.warning("CRM lookup failed: %s", str(exc) or exc.__class__.__name__)
        if error:
            return AccountOutcome(
                Account(source="unavailable"), team.default_tier,
                [f"CRM unavailable ({error}) · account and tier not checked"],
            )
        if account is None:
            return AccountOutcome(Account(source="none"), team.default_tier)
        if not account.tier:
            return AccountOutcome(account, team.default_tier)
        tier = team.match_tier(account.tier)
        if tier is None:
            return AccountOutcome(
                account, team.default_tier,
                [f"CRM tier {_preview(account.tier, 40)!r} is not one of the team's tiers · default tier applied"],
            )
        return AccountOutcome(account, tier)

    def _new_id(self, tx: Tx, external_id: str) -> str:
        base = _safe_id(external_id)
        candidate, n = base, 2
        while tx.exists(candidate):
            candidate, n = f"{base}-{n}", n + 1
        return candidate

    async def ingest(self, incoming: IncomingTicket, resume: bool = False) -> Ticket | None:
        """Run the intake pipeline. Returns None for a duplicate external id.

        1. The ticket is saved at once with an owner, routed on defaults.
        2. The account lookup and the AI suggestion follow; their result is applied
           as an update, re-routing when the destination changes, but never over a
           change a person made in the meantime.
        3. Write-back to the ticketing system, then the cited draft.
        With `resume`, a ticket whose intake did not finish (an earlier attempt
        failed) is picked up again instead of being treated as a duplicate.
        """
        ticket = self._admit(incoming, resume)
        if ticket is None:
            return None
        account = await self._lookup_account(incoming.customer_email)
        c = await self._classify(incoming)
        now = self.now()
        ticket = self._update(ticket.id, lambda t, tx: self._apply_intake(t, tx, account, c, now))
        ticket = await self._write_back(ticket)
        return await self._draft(ticket.id, actor="system", regenerate=False, finish_intake=True)

    def _admit(self, incoming: IncomingTicket, resume: bool) -> Ticket | None:
        """Step 1: save the ticket with an owner straight away, on rule-based defaults."""
        team = self.team
        now = self.now()
        created = incoming.created_at or now
        inquiry, skill, priority = self._defaults()
        language = incoming.language or team.default_language
        with self.store.transaction() as tx:
            existing = tx.get_by_external(incoming.external_id)
            if existing is not None:
                resumable = existing.intake_pending or existing.intake_error is not None
                return existing if resume and resumable else None
            account = Account(source="pending" if self.crm is not None else "none")
            fields = RoutingFields(inquiry=inquiry, skill=skill, language=language, tier=team.default_tier)
            result = route(team, tx.load_counts(), None, priority, fields, False, now, self._active(tx))
            ticket = Ticket(
                id=self._new_id(tx, incoming.external_id),
                external_id=incoming.external_id,
                subject=incoming.subject,
                preview=_preview(incoming.body),
                customer_name=incoming.customer_name,
                customer_email=incoming.customer_email,
                channel=incoming.channel,
                account=account,
                inquiry=inquiry,
                skill=skill,
                language=language,
                tier=team.default_tier,
                priority=priority,
                owner=result.person.id,
                assigned_why=[account_reason(account, team.default_tier), PENDING_REASON, *result.why],
                needs_review=True,
                review_reasons=[PENDING_REASON],
                hold_inquiry=True,
                hold_priority=True,
                intake_pending=True,
                assigned_fallback=result.fallback,
                created_at=created,
                messages=[Message(sender="customer", text=incoming.body, time=created)],
                closing=default_closing(team, result.person.id),
            )
            sla.refresh_breach(team, ticket, now)
            _event(
                ticket, "assigned", "system", now,
                f"Assigned to {result.person.name}" + (" (supervisor fallback)" if result.fallback else ""),
                to_id=result.person.id,
            )
            tx.save(ticket)
        return ticket

    def _apply_intake(self, t: Ticket, tx: Tx, a: AccountOutcome, c: ClassifyOutcome, now: datetime) -> None:
        """Step 2: apply the account and the suggestion, keeping every change a person made."""
        team = self.team
        locked = _routing_locked(t)
        acted = _human_acted(t)
        t.intake_error = None
        t.account = a.account
        if not locked:
            t.tier, t.inquiry, t.skill, t.language = a.tier, c.inquiry, c.skill, c.language
            t.hold_inquiry = c.fallback
        if not t.priority_confirmed:
            t.priority = c.priority
            t.hold_priority = c.fallback or c.needs_review  # a flagged suggestion waits for a rep
        t.confidence = c.confidence
        flags = [*a.review_reasons, *c.review_reasons]
        kept: list[str] = []
        if not acted:
            load = dict(tx.load_counts())
            load[t.owner] = max(0, load.get(t.owner, 0) - 1)  # this ticket is counted under its default owner
            result = route(team, load, None, t.priority, t.fields, False, now, self._active(tx))
            t.assigned_fallback = result.fallback
            if result.person.id != t.owner:
                t.owner = result.person.id
                t.closing = default_closing(team, t.owner)
                _event(
                    t, "assigned", "system", now,
                    f"Reassigned to {result.person.name} after the account lookup and AI suggestion"
                    + (" (supervisor fallback)" if result.fallback else ""),
                    to_id=result.person.id,
                )
            routing_why = result.why
        else:
            routing_why = assignment_reasons(team, t, now)[1:]
            if not locked:
                load = tx.load_counts()
                would = route(team, load, t.owner, t.priority, t.fields, False, now, self._active(tx))
                owner = team.find_staff(t.owner)
                fits = owner is not None and (
                    team.restricted.get(t.inquiry) in owner.qualifications if t.inquiry in team.restricted
                    else t.inquiry in owner.inquiries
                )
                if not fits and would.person.id != t.owner:
                    kept.append(
                        f"Owner kept because a rep already worked on the ticket; the suggestion fits "
                        f"{would.person.name} better"
                    )
        if locked:  # a rep already decided the routing; only the account line is brought up to date
            t.assigned_why = [account_reason(t.account, t.tier), *t.assigned_why[1:]]
            t.review_reasons = [r for r in t.review_reasons if r != PENDING_REASON]
        else:
            t.review_reasons = flags + kept
            t.needs_review = bool(t.review_reasons)
            t.assigned_why = [account_reason(t.account, t.tier), c.reason, *t.review_reasons, *routing_why]
        sla.refresh_breach(team, t, now)

    def intake_failed(self, external_id: str, error: str) -> Ticket | None:
        """The intake worker gave up: keep the default routing, flag the ticket, stop showing it as pending."""
        with self.store.transaction() as tx:
            t = tx.get_by_external(external_id)
        if t is None or not t.intake_pending:
            return t
        now = self.now()

        def change(t: Ticket, tx: Tx) -> object:
            if not t.intake_pending:
                return False
            t.intake_pending = False
            t.intake_error = error[:300]
            reason = "Automatic intake did not finish · default routing kept, check the inquiry, priority and account"
            t.review_reasons = [r for r in t.review_reasons if r != PENDING_REASON] + [reason]
            if not t.routing_confirmed:
                t.needs_review = True
            _event(t, "intake", "system", now, f"Automatic intake did not finish: {t.intake_error}")
            return None

        return self._update(t.id, change)

    async def _draft(self, ticket_id: str, actor: str, regenerate: bool, finish_intake: bool = False) -> Ticket:
        """Step 6: search the knowledge base, draft, keep only verified citations, check support.

        Only public articles reach the model. Each kept paragraph carries a copy of its
        source and goes through the support check (rules always, the AI check when a
        model is configured); a flagged paragraph needs the rep's confirmation.
        """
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
                found = await self.kb.search(cap_query(f"{ticket.subject}\n{text}"), limit=SEARCH_FETCH)
                hits = [h for h in found if h.article.audience == "public"][:SEARCH_LIMIT]
                result = await self.model.draft(ticket, hits)
                if not result.unsupported:
                    blocks = prepare_blocks(result.blocks, hits, self.team.commitment_words)
                    await self._support_check(blocks)
                closing = result.closing
            except Exception as exc:
                log.warning("Drafting failed for %s: %s", ticket.external_id, exc)
                problem = f"Draft unavailable ({error_category(exc)}). Write the reply manually or try again."

        now = self.now()

        def record(t: Ticket, tx: Tx) -> None:
            if finish_intake:
                t.intake_pending = False
                if t.draft or t.manual.strip() or t.approved:
                    return  # a rep was quicker than the draft: keep their work
            t.draft = blocks
            t.unsupported = not blocks
            if blocks:
                t.closing = closing.strip() or default_closing(self.team, t.owner)
                t.closing_edited = False
                workflow.check_closing(t, self.team.commitment_words)
            elif not t.closing:
                t.closing = default_closing(self.team, t.owner)
            if regenerate:
                _event(t, "regenerated", actor, now, "Regenerated the draft" + (f": {problem}" if problem else ""))
            elif problem:
                _event(t, "draft", "system", now, problem)
            flagged = sum(1 for b in blocks if b.needs_recheck)
            if flagged:
                _event(
                    t, "draft", "system", now,
                    f"Support check flagged {flagged} of {len(blocks)} paragraph(s) for the rep to confirm",
                )

        return self._update(ticket_id, record)

    async def _support_check(self, blocks: list[DraftBlock]) -> None:
        """The AI support check: one verdict per paragraph, advisory note always, flag when unsupported.

        One model call for the whole draft when the model offers `check_support`,
        otherwise one `recheck` per paragraph, all bounded by SUPPORT_CHECK_TIMEOUT.
        A check that fails, times out or returns the wrong number of verdicts flags every
        paragraph: the rule check cannot judge meaning, so the rep confirms each one.
        """
        if self.model is None or not blocks:
            return
        pairs = [(b.text, Passage(heading=b.source_heading or "", text=b.snapshot or "")) for b in blocks]
        try:
            batch = getattr(self.model, "check_support", None)
            if batch is not None:
                verdicts = await asyncio.wait_for(batch(pairs), SUPPORT_CHECK_TIMEOUT)
            else:
                verdicts = await asyncio.wait_for(
                    asyncio.gather(*(self.model.recheck(c, p) for c, p in pairs)), SUPPORT_CHECK_TIMEOUT
                )
            if len(verdicts) != len(blocks):
                raise ModelError("The support check returned a different number of verdicts.")
        except Exception as exc:
            log.warning("AI support check failed: %s", exc)
            why = error_category(exc)
            for b in blocks:
                b.recheck_note = f"Automatic AI support check unavailable ({why})."
                _flag(b, f"the AI support check did not complete ({why}), so compare this claim with its source")
            return
        for b, v in zip(blocks, verdicts, strict=False):
            b.recheck_note = ("Looks supported: " if v.supported else "May not be supported: ") + v.note
            if not v.supported:
                _flag(b, "the AI support check found the claim may not be supported by its source")

    # ------------------------------------------------------------- use cases

    def route_preview(
        self, ticket_id: str, fields: RoutingFields, specialist: bool
    ) -> RouteResult:
        now = self.now()
        with self.store.transaction() as tx:
            t = self._load(tx, ticket_id)
            fields = self.check_fields(fields, t)
            load = tx.load_counts()
            active = self._active(tx)
        return route(self.team, load, t.owner, t.priority, fields, specialist, now, active)

    async def request_handoff(
        self, ticket_id: str, fields: RoutingFields, specialist: bool, note: str, actor: str | None
    ) -> Ticket:
        def change(t: Ticket, tx: Tx, now: datetime) -> None:
            checked = self.check_fields(fields, t)
            workflow.request_handoff(
                self.team, tx.load_counts(), t, checked, specialist, note, actor, now, self._active(tx)
            )

        return await self._mutate(ticket_id, actor, change)

    def check_fields(self, fields: RoutingFields, ticket: Ticket | None = None) -> RoutingFields:
        """Validate routing fields against the team file; returns them in the team's spelling.

        The language must be one somebody on the team answers in (the ticket's current
        language is accepted unchanged, so a handoff that only changes the skill still works).
        """
        team = self.team
        if fields.inquiry not in team.inquiry_types:
            raise InvalidField(f"Unknown inquiry type: {fields.inquiry}")
        if fields.skill not in team.inquiry_types[fields.inquiry]:
            raise InvalidField(f"Unknown skill for {fields.inquiry}: {fields.skill}")
        tier = team.match_tier(fields.tier)
        if tier is None:
            raise InvalidField(f"Unknown plan tier: {fields.tier}. Use one of: {', '.join(team.tiers)}.")
        language = team.match_language(fields.language)
        if language is None:
            if ticket is None or fields.language != ticket.language:
                raise InvalidField(
                    f"Nobody on the team answers in {fields.language!r}. Use one of: {', '.join(team.languages)}."
                )
            language = fields.language
        return RoutingFields(inquiry=fields.inquiry, skill=fields.skill, language=language, tier=tier)

    def _supervisor(self, actor: str | None) -> str:
        actor = self._actor(actor)
        if not self.team.is_supervisor(actor):
            raise WorkflowError("Only a supervisor can reassign a ticket directly. Ask the owner for a handoff.")
        return actor

    def reassign_preview(
        self, ticket_id: str, fields: RoutingFields | None, to_id: str | None, actor: str | None
    ) -> RouteResult:
        """Where a supervisor's reassignment would go (same rules as `reassign`)."""
        self._supervisor(actor)
        now = self.now()
        with self.store.transaction() as tx:
            t = self._load(tx, ticket_id)
            checked = self.check_fields(fields, t) if fields is not None else t.fields
            load = tx.load_counts()
            active = self._active(tx)
        return workflow.reassign_destination(self.team, load, t, checked, to_id, now, active)

    async def reassign(
        self, ticket_id: str, fields: RoutingFields | None, to_id: str | None, reason: str, actor: str | None
    ) -> Ticket:
        """A supervisor moves the ticket at once (see workflow.reassign). Recorded in history."""
        actor = self._supervisor(actor)

        def change(t: Ticket, tx: Tx, now: datetime) -> None:
            checked = self.check_fields(fields, t) if fields is not None else t.fields
            result = workflow.reassign(
                self.team, tx.load_counts(), t, checked, to_id, reason, actor, now, self._active(tx)
            )
            supervisor = self.team.get_staff(actor)
            t.assigned_why = [
                account_reason(t.account, t.tier), f"Reassigned by {supervisor.name}: {reason.strip()}", *result.why,
            ]

        return await self._mutate(ticket_id, actor, change)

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
                workflow.edit_block(t, index, text, actor, now, self.team.commitment_words)
            if closing is not None:
                workflow.edit_closing(t, closing, actor, now, self.team.commitment_words)
            if manual is not None:
                workflow.set_manual(t, manual, actor, now)
            if not edits and closing is None and manual is None:
                workflow._require_owner(t, actor, "Only the assigned representative can edit the reply.")

        return await self._mutate(ticket_id, actor, change)

    async def mark_checked(self, ticket_id: str, index: int, actor: str | None) -> Ticket:
        return await self._mutate(
            ticket_id, actor, lambda t, tx, now: workflow.mark_rechecked(t, index, actor, now)
        )

    async def delete_block(self, ticket_id: str, index: int, actor: str | None) -> Ticket:
        return await self._mutate(
            ticket_id, actor, lambda t, tx, now: workflow.delete_block(t, index, actor, now)
        )

    async def confirm_closing(self, ticket_id: str, actor: str | None) -> Ticket:
        return await self._mutate(
            ticket_id, actor, lambda t, tx, now: workflow.confirm_closing(t, actor, now)
        )

    async def recheck(self, ticket_id: str, index: int, actor: str | None) -> Ticket:
        """Ask the model for an advisory verdict on the source copy the rep sees.

        A person still confirms with mark_checked.
        """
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
        if block.snapshot is not None:
            passage = Passage(heading=block.source_heading or "", text=block.snapshot)
        else:
            try:
                article = await self.get_article(block.article_id)
            except Exception as exc:
                log.warning("Article lookup failed: %s", exc)
                raise WorkflowError("The knowledge base could not be reached. Try again shortly.") from exc
            if article is None or not 0 <= block.passage < len(article.passages):
                raise WorkflowError("The cited source could not be found.")
            passage = article.passages[block.passage]
        try:
            verdict = await self.model.recheck(block.text, passage)
            note = ("Looks supported: " if verdict.supported else "May not be supported: ") + verdict.note
        except Exception as exc:
            log.warning("Advisory recheck failed: %s", exc)
            note = f"Advisory check unavailable ({error_category(exc)})."
        text = block.text

        def change(t: Ticket, tx: Tx, now: datetime) -> None:
            if index < len(t.draft) and t.draft[index].text == text:
                t.draft[index].recheck_note = note
                _event(t, "rechecked", actor, now, f"Asked the AI to recheck paragraph {index + 1}", after=note[:300])

        return await self._mutate(ticket_id, actor, change)

    async def regenerate(self, ticket_id: str, actor: str | None) -> Ticket:
        """Explicit, owner only. Replaces the draft (human edits are replaced on purpose)."""
        actor = self._actor(actor)
        t = self.get_ticket(ticket_id)
        workflow._require_owner(t, actor, "Only the assigned representative can regenerate the draft.")
        if t.status == "Resolved":
            raise WorkflowError("This ticket is resolved. Reopen it to reply.")
        return await self._draft(ticket_id, actor=actor, regenerate=True)

    async def _current_sources(self, ticket: Ticket) -> dict[str, object]:
        """Article id -> the article now, None when it is gone, or SOURCE_UNREADABLE on a KB failure."""
        out: dict[str, object] = {}
        for b in ticket.draft:
            if b.article_id and b.article_id not in out:
                if self.kb is None:
                    out[b.article_id] = workflow.SOURCE_UNREADABLE
                    continue
                try:
                    out[b.article_id] = await self.kb.get_article(b.article_id)
                except Exception as exc:
                    log.warning("Article lookup failed at approval: %s", exc)
                    out[b.article_id] = workflow.SOURCE_UNREADABLE
        return out

    async def approve(self, ticket_id: str, actor: str | None) -> Ticket:
        """Approve the reply, then save it as a private note in the ticketing system.

        Every cited paragraph is compared with its source first. A changed or missing
        source is recorded on the paragraph and the approval is refused until the rep
        has confirmed it against the text now shown.
        """
        actor = self._actor(actor)
        current = await self._current_sources(self.get_ticket(ticket_id))
        now = self.now()
        problems: list[str] = []

        def change(t: Ticket, tx: Tx) -> None:
            problems.clear()
            workflow.check_can_approve(t, actor, self.team)
            problems.extend(workflow.reverify_sources(t, current, actor, now))
            if not problems:
                if t.tier in self.team.sla_targets and t.priority in self.team.sla_targets[t.tier]:
                    sla.refresh_breach(self.team, t, now)  # the clock stops at this approval
                workflow.approve(t, actor, now, team=self.team)

        t = self._update(ticket_id, change)
        if problems:
            raise WorkflowError("Not approved. " + " ".join(problems) + " Check the sources panel, then approve again.")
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
        """Write approved reply `index` as an internal note, at most once.

        The write is claimed in the ticket first (a lease), so a concurrent retry does
        nothing. A retry after a failed attempt first looks for a note carrying this
        approval's reference: the earlier attempt may have created it although its
        answer was lost.
        """
        now = self.now()
        prior_attempts = -1

        def claim(t: Ticket, tx: Tx) -> object:
            nonlocal prior_attempts
            prior_attempts = -1
            r = t.approved[index]
            if r.note_ref is not None:
                return False
            if r.note_writing_since is not None and now - r.note_writing_since < NOTE_LEASE:
                return False  # another request is writing this note right now
            prior_attempts = r.note_attempts
            r.note_attempts += 1
            r.note_writing_since = now
            return None

        t = self._update(ticket_id, claim)
        if prior_attempts < 0:
            return t
        reply = t.approved[index]
        note_ref: str | None = None
        found_earlier = False
        error: str | None = None
        if self.ticketing is None:
            error = "No ticketing system is configured."
        else:
            try:
                lister = getattr(self.ticketing, "list_notes", None)
                if prior_attempts > 0 and lister is not None:
                    marker = NOTE_MARKER + reply.id
                    for note_id, body in await lister(t.external_id):
                        if marker in body:
                            note_ref, found_earlier = note_id or "saved", True
                            break
                if note_ref is None:
                    created = await self.ticketing.add_private_note(t.external_id, format_note(self.team, reply))
                    note_ref = created or "saved"  # created, but the system returned no id
            except Exception as exc:
                log.warning("Private note failed for %s: %s", t.external_id, str(exc) or exc.__class__.__name__)
                error = f"Not saved ({error_category(exc)}); details are in the server log"
        now = self.now()

        def record(t: Ticket, tx: Tx) -> None:
            r = t.approved[index]
            r.note_writing_since = None
            if error:
                r.note_error = error
                _event(t, "note", "system", now, f"Internal note failed, retry when ready: {error}")
            else:
                r.note_ref, r.note_error = note_ref, None
                _event(
                    t, "note", "system", now,
                    "Found the internal note saved by an earlier attempt" if found_earlier
                    else "Saved as an internal note on the ticket",
                )

        t = self._update(ticket_id, record)
        if t.sync_error:
            t = await self._write_back(t)
        return t


def _flag(block: DraftBlock, reason: str) -> None:
    block.needs_recheck = True
    block.check_note = (block.check_note + "; " if block.check_note else "Check before approving: ") + reason


def prepare_blocks(
    blocks: Iterable[DraftBlock], hits: Iterable[SearchHit], words: Sequence[str] | None = None
) -> list[DraftBlock]:
    """Keep only blocks that cite a public passage among the hits, and prepare each for review.

    Each kept block gets a copy of its source (snapshot, title, heading, url), the
    AI's original wording, its supporting quote(s) and the rule-based support check.
    A quote from the model is kept only if it is word for word in the passage;
    otherwise it is dropped and the block is flagged. Without a model quote, the
    passage sentence closest to the claim is pointed at (a pointer, not a proof).
    """
    allowed = {(h.article.id, h.passage): h for h in hits if h.article.audience == "public"}
    kept: list[DraftBlock] = []
    for b in blocks:
        if b.article_id is None or b.passage is None or not b.text.strip():
            continue
        hit = allowed.get((b.article_id, b.passage))
        if hit is None or not 0 <= hit.passage < len(hit.article.passages):
            continue
        p = hit.article.passages[hit.passage]
        text = b.text.strip()
        nb = DraftBlock(
            text=text, article_id=b.article_id, passage=b.passage, original_text=text,
            snapshot=p.text, source_title=hit.article.title, source_heading=p.heading,
            source_url=hit.article.url,
        )
        raw = [support_check.clean_quote(q) for q in b.quotes if isinstance(q, str) and q.strip()]
        good = [q for q in raw if support_check.is_verbatim(q, p.text)]
        if len(good) < len(raw):
            _flag(nb, "the AI's supporting quote is not word for word in the source, so it was dropped")
        if not raw:
            good = support_check.locate_support(text, p.text)
        nb.quotes = list(dict.fromkeys(good))
        reasons = support_check.unsupported_wording(text, p.text, words)
        if reasons:
            _flag(nb, "; ".join(reasons))
        kept.append(nb)
    return kept


def _local_time(team: TeamConfig, when: datetime) -> str:
    from zoneinfo import ZoneInfo

    return when.astimezone(ZoneInfo(team.timezone)).strftime("%Y-%m-%d %H:%M ") + team.timezone


def format_note(team: TeamConfig, reply: ApprovedReply) -> str:
    """The private note: the approved body with numbered markers, then the sources.

    Each source quotes the text the rep reviewed and confirmed (the snapshot), not
    the article as it is now. The last line is the approval reference, which lets
    a retry recognise a note an earlier attempt already created.
    """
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
            passage = "passage ?" if s["passage"] is None else f"passage {int(s['passage']) + 1}"
            lines.append(f"[{numbers[key]}] {title} ({s['article_id']}, {passage})")
            if s.get("quote"):
                lines.append(f'    "{s["quote"]}"')
            supporting = [q for q in s.get("supporting") or [] if q.strip() != (s.get("quote") or "").strip()]
            for q in supporting:
                lines.append(f'    Supporting sentence: "{q}"')
            status = s.get("status")
            if status == "missing":
                lines.append(
                    "    (No longer in the knowledge base: quoted as saved with the draft and confirmed by the rep.)"
                )
            elif status == "unverified":
                lines.append(
                    "    (The knowledge base could not be re-read at approval: quoted as reviewed by the rep.)"
                )
    lines += ["", f"{NOTE_MARKER}{reply.id}"]
    return "\n".join(lines)
