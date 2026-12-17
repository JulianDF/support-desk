"""Ownership, handoff, approval and resolution rules (ported from the mock).

Functions change the ticket in place and raise WorkflowError when a rule is broken.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime

from support_desk.models import (
    ApprovedReply,
    Article,
    Handoff,
    HistoryEvent,
    RouteResult,
    RoutingFields,
    TeamConfig,
    Ticket,
)
from support_desk.rules import sla
from support_desk.rules.routing import route


class WorkflowError(Exception):
    """A business rule was broken. The message is shown to the rep."""


def _event(ticket: Ticket, type_: str, actor: str, now: datetime, text: str, **kw) -> None:
    ticket.history.append(HistoryEvent(type=type_, actor=actor, time=now, text=text, **kw))


def _require_owner(ticket: Ticket, actor: str, message: str) -> None:
    if ticket.owner != actor:
        raise WorkflowError(message)


def request_handoff(
    team: TeamConfig,
    load: Mapping[str, int],
    ticket: Ticket,
    fields: RoutingFields,
    specialist: bool,
    note: str,
    actor: str,
    now: datetime,
) -> RouteResult:
    """Ask another person to take the ticket. Ownership stays until they accept."""
    if ticket.pending:
        raise WorkflowError("A handoff is already pending.")
    if ticket.status == "Resolved":
        raise WorkflowError("Reopen this ticket before requesting a handoff.")
    _require_owner(ticket, actor, "Only the current owner can request this handoff.")
    destination = route(team, load, ticket.owner, ticket.priority, fields, specialist, now)
    if destination.person.id == ticket.owner:
        raise WorkflowError(
            "You remain accountable. No alternate recipient is available; "
            "coordinate coverage manually."
        )
    note = note.strip()
    ticket.pending = Handoff(
        from_id=ticket.owner,
        to_id=destination.person.id,
        fields=fields,
        specialist=bool(specialist),
        note=note,
        time=now,
        why=destination.why,
        fallback=destination.fallback,
    )
    _event(
        ticket,
        "requested",
        actor,
        now,
        note or "Routing correction",
        to_id=destination.person.id,
        before=f"{ticket.inquiry} / {ticket.skill}",
        after=f"{fields.inquiry} / {fields.skill}",
    )
    return destination


def _switch_signoff(ticket: Ticket, first_name: str) -> None:
    """Replace the last line of the closing (the sign-off name) with the new owner."""
    if ticket.closing_edited or not ticket.closing.strip():
        return
    lines = ticket.closing.rstrip().split("\n")
    if len(lines) > 1:
        lines[-1] = first_name
        ticket.closing = "\n".join(lines)


def accept_handoff(team: TeamConfig, ticket: Ticket, actor: str, now: datetime) -> None:
    """The requested recipient takes ownership and the pending fields are applied."""
    pending = ticket.pending
    if pending is None or pending.to_id != actor:
        raise WorkflowError("Only the requested recipient can accept.")
    ticket.owner = actor
    ticket.inquiry = pending.fields.inquiry
    ticket.skill = pending.fields.skill
    ticket.language = pending.fields.language
    ticket.tier = pending.fields.tier
    ticket.reassigned_by = pending.from_id
    ticket.routing_confirmed = True
    ticket.needs_review = False
    _switch_signoff(ticket, team.get_staff(actor).first_name)
    _event(
        ticket,
        "accepted",
        actor,
        now,
        pending.note or "Handoff accepted",
        from_id=pending.from_id,
        after=f"{ticket.inquiry} / {ticket.skill}",
    )
    ticket.pending = None


def cancel_handoff(ticket: Ticket, actor: str, now: datetime) -> None:
    """The owner or the recipient withdraws the request. Ownership is unchanged."""
    pending = ticket.pending
    if pending is None:
        raise WorkflowError("There is no pending handoff.")
    if actor not in (ticket.owner, pending.to_id):
        raise WorkflowError("Only the owner or the recipient can cancel this handoff.")
    ticket.pending = None
    _event(ticket, "cancelled", actor, now, "Handoff cancelled", to_id=pending.to_id)


def confirm_routing(ticket: Ticket, actor: str, now: datetime) -> None:
    _require_owner(ticket, actor, "Only the assigned representative can confirm the inquiry.")
    ticket.routing_confirmed = True
    ticket.needs_review = False
    _event(ticket, "routing", actor, now, "Confirmed inquiry")


def confirm_priority(ticket: Ticket, actor: str, now: datetime) -> None:
    _require_owner(ticket, actor, "Only the assigned representative can confirm the priority.")
    ticket.priority_confirmed = True
    _event(ticket, "priority", actor, now, "Confirmed priority")


def set_priority(
    team: TeamConfig, ticket: Ticket, priority: str, actor: str, now: datetime
) -> None:
    """Change the priority. The deadline is rebased; breach evidence is kept."""
    _require_owner(ticket, actor, "Only the assigned representative can change the priority.")
    if priority not in team.priorities:
        raise WorkflowError(f"Unknown priority: {priority}")
    before = ticket.priority
    ticket.priority = priority
    ticket.priority_confirmed = True
    sla.rebase(team, ticket, now)
    _event(ticket, "priority", actor, now, "Changed priority", before=before, after=priority)


def resolve(ticket: Ticket, actor: str, now: datetime) -> None:
    _require_owner(ticket, actor, "Only the assigned representative can resolve this ticket.")
    ticket.status = "Resolved"
    _event(ticket, "resolved", actor, now, "Resolved the ticket")


def reopen(ticket: Ticket, actor: str, now: datetime) -> None:
    _require_owner(ticket, actor, "Only the assigned representative can reopen this ticket.")
    ticket.status = "Open"
    _event(ticket, "reopened", actor, now, "Reopened the ticket")


def edit_block(ticket: Ticket, index: int, text: str, actor: str) -> None:
    """Change one claim. A cited claim whose text changes must be rechecked."""
    _require_owner(ticket, actor, "Only the assigned representative can edit the reply.")
    if not 0 <= index < len(ticket.draft):
        raise WorkflowError("There is no such paragraph in the draft.")
    block = ticket.draft[index]
    if text != block.text:
        block.text = text
        if block.article_id is not None:
            block.needs_recheck = True
            block.recheck_note = None


def edit_closing(ticket: Ticket, text: str, actor: str) -> None:
    """Change the sign-off. Marks it as human-edited so a handoff will not rewrite it."""
    _require_owner(ticket, actor, "Only the assigned representative can edit the reply.")
    if text != ticket.closing:
        ticket.closing = text
        ticket.closing_edited = True


def set_manual(ticket: Ticket, text: str, actor: str) -> None:
    """Set the manually written reply used when there is no draft."""
    _require_owner(ticket, actor, "Only the assigned representative can edit the reply.")
    ticket.manual = text


def mark_rechecked(ticket: Ticket, index: int, actor: str) -> None:
    """Human confirmation that an edited claim still matches its source."""
    _require_owner(ticket, actor, "Only the assigned representative can recheck sources.")
    if not 0 <= index < len(ticket.draft):
        raise WorkflowError("There is no such paragraph in the draft.")
    ticket.draft[index].needs_recheck = False


def approve(
    ticket: Ticket,
    actor: str,
    now: datetime,
    articles: Mapping[str, Article] | None = None,
) -> ApprovedReply:
    """Approve the reply. Nothing is sent here; the caller records the internal note.

    `articles` is optional and only used to fill source titles and exact quotes.
    """
    _require_owner(ticket, actor, "Only the assigned representative can approve.")
    if ticket.status == "Resolved":
        raise WorkflowError("This ticket is resolved. Reopen it to reply.")
    if any(b.needs_recheck for b in ticket.draft):
        raise WorkflowError("Recheck the sources for edited claims before approving.")
    if ticket.draft:
        body = "\n\n".join(b.text.strip() for b in ticket.draft)
        if ticket.closing.strip():
            body += "\n\n" + ticket.closing.strip()
    else:
        body = ticket.manual.strip()
    if not body or any(not b.text.strip() for b in ticket.draft):
        raise WorkflowError("Write a complete reply before approving.")

    sources: list[dict] = []
    for b in ticket.draft:
        if b.article_id is None:
            continue
        article = (articles or {}).get(b.article_id)
        title, quote = "", ""
        if article is not None:
            title = article.title
            if b.passage is not None and 0 <= b.passage < len(article.passages):
                quote = article.passages[b.passage].text
        sources.append(
            {
                "article_id": b.article_id,
                "passage": b.passage,
                "title": title,
                "quote": quote,
                "approved_text": b.text,
            }
        )
    reply = ApprovedReply(body=body, actor=actor, time=now, sources=sources)
    ticket.approved.append(reply)
    ticket.status = "Waiting"
    ticket.draft = []
    ticket.manual = ""
    _event(ticket, "approved", actor, now, "Approved a reply")
    return reply
