"""Ownership, handoff, approval and resolution rules (ported from the mock).

Functions change the ticket in place and raise WorkflowError when a rule is broken.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from datetime import datetime, timedelta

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
from support_desk.rules import sla, support_check
from support_desk.rules.routing import eligible_staff, escalation_rule, route

PREVIEW = 300  # characters of text kept in a history event's before/after
COALESCE = timedelta(minutes=15)  # repeated saves of the same edit merge into one history event


class WorkflowError(Exception):
    """A business rule was broken. The message is shown to the rep."""


def _event(ticket: Ticket, type_: str, actor: str, now: datetime, text: str, **kw) -> None:
    ticket.history.append(HistoryEvent(type=type_, actor=actor, time=now, text=text, **kw))


def _require_owner(ticket: Ticket, actor: str, message: str) -> None:
    if ticket.owner != actor:
        raise WorkflowError(message)


def _clip(text: str | None, limit: int = PREVIEW) -> str:
    flat = " ".join((text or "").split())
    return flat if len(flat) <= limit else flat[: limit - 1].rstrip() + "…"


def _edit_event(ticket: Ticket, type_: str, actor: str, now: datetime, text: str, before: str, after: str) -> None:
    """Record a text edit. The reply is saved as the rep types, so consecutive saves of the same
    field by the same person within COALESCE update one event: it keeps the first `before` and
    the latest `after`."""
    last = ticket.history[-1] if ticket.history else None
    if (
        last is not None and last.type == type_ and last.actor == actor and last.text == text
        and now - last.time <= COALESCE
    ):
        last.after = _clip(after)
        last.time = now
        return
    _event(ticket, type_, actor, now, text, before=_clip(before) or "(empty)", after=_clip(after))


def _routing_label(fields: RoutingFields | Ticket) -> str:
    return f"{fields.inquiry} / {fields.skill} · {fields.language} · {fields.tier}"


def _require_tier_reason(ticket: Ticket, fields: RoutingFields, reason: str) -> None:
    if fields.tier != ticket.tier and not reason.strip():
        raise WorkflowError(
            f"Give a reason for changing the plan from {ticket.tier} to {fields.tier}: "
            "the plan sets the response target."
        )


def _record_tier_change(
    ticket: Ticket, team: TeamConfig, before: str, actor: str, now: datetime, reason: str,
    involved: Sequence[str] = (),
) -> None:
    """Record a plan tier change (it changes the response target) and whether a supervisor
    (the actor or another person `involved`) took part, which counts as a review."""
    if ticket.tier == before:
        return
    ticket.tier_reviewed_by = next((p for p in (actor, *involved) if team.is_supervisor(p)), None)
    _event(ticket, "tier", actor, now, reason or "Changed the plan tier", before=before, after=ticket.tier)


def request_handoff(
    team: TeamConfig,
    load: Mapping[str, int],
    ticket: Ticket,
    fields: RoutingFields,
    specialist: bool,
    note: str,
    actor: str,
    now: datetime,
    active: Collection[str] | None = None,
) -> RouteResult:
    """Ask another person to take the ticket. Ownership stays until they accept."""
    if ticket.pending:
        raise WorkflowError("A handoff is already pending.")
    if ticket.status == "Resolved":
        raise WorkflowError("Reopen this ticket before requesting a handoff.")
    _require_owner(ticket, actor, "Only the current owner can request this handoff.")
    _require_tier_reason(ticket, fields, note)
    destination = route(team, load, ticket.owner, ticket.priority, fields, specialist, now, active)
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
        before=_routing_label(ticket),
        after=_routing_label(fields),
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
    if ticket.status == "Resolved":
        raise WorkflowError("This ticket is resolved; the handoff no longer applies.")
    before = _routing_label(ticket)
    tier_before = ticket.tier
    ticket.owner = actor
    ticket.inquiry = pending.fields.inquiry
    ticket.skill = pending.fields.skill
    ticket.language = pending.fields.language
    ticket.tier = pending.fields.tier
    ticket.reassigned_by = pending.from_id
    ticket.routing_confirmed = True
    ticket.needs_review = False
    ticket.assigned_fallback = pending.fallback
    _switch_signoff(ticket, team.get_staff(actor).first_name)
    _event(
        ticket,
        "accepted",
        actor,
        now,
        pending.note or "Handoff accepted",
        from_id=pending.from_id,
        before=before,
        after=_routing_label(ticket),
    )
    # Requested by the previous owner, accepted by the new one: a supervisor on either side reviews it.
    _record_tier_change(ticket, team, tier_before, actor, now, pending.note, involved=(pending.from_id,))
    ticket.pending = None


def reassign(
    team: TeamConfig,
    load: Mapping[str, int],
    ticket: Ticket,
    fields: RoutingFields,
    to_id: str | None,
    reason: str,
    actor: str,
    now: datetime,
    active: Collection[str] | None = None,
) -> RouteResult:
    """A supervisor moves the ticket to another rep at once.

    This is the documented exception to handoff-on-acceptance: a supervisor takes the
    decision when the owner is away (off sick, deactivated, removed from the team file)
    or the ticket sits with a fallback owner. The destination is the rep the routing
    rules choose, or a named rep who meets the same requirements. The reason is
    mandatory and recorded with the actor, the previous and the new owner. A pending
    handoff is cancelled first.
    """
    if not team.is_supervisor(actor):
        raise WorkflowError("Only a supervisor can reassign a ticket directly. Ask the owner for a handoff.")
    reason = reason.strip()
    if not reason:
        raise WorkflowError("Give a reason for the reassignment. It is recorded in the ticket activity.")
    if ticket.status == "Resolved":
        raise WorkflowError("This ticket is resolved. It does not need a new owner.")
    destination = reassign_destination(team, load, ticket, fields, to_id, now, active)
    if destination.person.id == ticket.owner:
        raise WorkflowError(f"{destination.person.name} already owns this ticket.")
    if ticket.pending is not None:
        _event(
            ticket, "cancelled", actor, now, "Handoff cancelled by the supervisor's reassignment",
            to_id=ticket.pending.to_id,
        )
        ticket.pending = None
    previous = ticket.owner
    before = _routing_label(ticket)
    tier_before = ticket.tier
    ticket.owner = destination.person.id
    ticket.inquiry, ticket.skill = fields.inquiry, fields.skill
    ticket.language, ticket.tier = fields.language, fields.tier
    ticket.reassigned_by = actor
    ticket.assigned_fallback = destination.fallback
    _switch_signoff(ticket, destination.person.first_name)
    _event(
        ticket, "reassigned", actor, now, reason, from_id=previous, to_id=destination.person.id,
        before=before, after=_routing_label(ticket),
    )
    _record_tier_change(ticket, team, tier_before, actor, now, reason)
    return destination


def reassign_destination(
    team: TeamConfig,
    load: Mapping[str, int],
    ticket: Ticket,
    fields: RoutingFields,
    to_id: str | None,
    now: datetime,
    active: Collection[str] | None = None,
) -> RouteResult:
    """Where a supervisor's reassignment goes: the routing rules' choice, or a named eligible rep."""
    if not to_id:
        return route(team, load, ticket.owner, ticket.priority, fields, False, now, active)
    person = team.find_staff(to_id)
    if person is None:
        raise WorkflowError("That person is not in the team file.")
    eligible, why = eligible_staff(team, ticket.priority, fields, False, now)
    if person not in eligible:
        raise WorkflowError(
            f"{person.name} does not meet the requirements for this ticket "
            f"({', '.join(requirements(team, ticket.priority, fields))}) "
            "or is not on shift. Choose an eligible rep, or let the routing rules choose."
        )
    if active is not None and person.id not in active:
        raise WorkflowError(f"{person.name} has no active login account, so could not work on the ticket.")
    return RouteResult(
        person=person,
        why=[*why, f"{fields.language} language match", f"On shift · {person.shift}" if person.shift else "On shift",
             "Chosen by a supervisor"],
        fallback=False,
    )


def requirements(team: TeamConfig, priority: str, fields: RoutingFields) -> list[str]:
    """What an owner needs for these fields, in words."""
    out = [f"speaks {fields.language}", "on shift"]
    qualification = team.restricted.get(fields.inquiry)
    if qualification:
        out.append(f"holds the {qualification} qualification")
    else:
        out.append(f"handles {fields.inquiry} · {fields.skill}")
        if escalation_rule(team, fields.tier, priority) is not None:
            out.append("on call")
    return out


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
    """Resolve the ticket. A pending handoff no longer applies and is cancelled."""
    _require_owner(ticket, actor, "Only the assigned representative can resolve this ticket.")
    if ticket.pending is not None:
        _event(ticket, "cancelled", actor, now, "Handoff cancelled because the ticket was resolved",
               to_id=ticket.pending.to_id)
        ticket.pending = None
    ticket.status = "Resolved"
    _event(ticket, "resolved", actor, now, "Resolved the ticket")


def reopen(ticket: Ticket, actor: str, now: datetime) -> None:
    _require_owner(ticket, actor, "Only the assigned representative can reopen this ticket.")
    ticket.status = "Open"
    _event(ticket, "reopened", actor, now, "Reopened the ticket")


def edit_block(
    ticket: Ticket, index: int, text: str, actor: str, now: datetime | None = None,
    words: Sequence[str] | None = None,
) -> None:
    """Change one claim. A cited claim whose text changes must be rechecked; the rule-based
    support check runs on the new wording so the rep sees what it trips on."""
    _require_owner(ticket, actor, "Only the assigned representative can edit the reply.")
    if not 0 <= index < len(ticket.draft):
        raise WorkflowError("There is no such paragraph in the draft.")
    block = ticket.draft[index]
    if text != block.text:
        before = block.text
        block.text = text
        if block.article_id is not None:
            block.needs_recheck = True
            block.recheck_note = None
            block.confirmed_by = block.confirmed_at = None
            if block.source_status == "ok":
                # The draft-time flag was about the old wording: check the new wording instead.
                reasons = support_check.unsupported_wording(text, block.snapshot or "", words) if block.snapshot else []
                block.check_note = "Check before approving: " + "; ".join(reasons) if reasons else None
        if now is not None:
            _edit_event(ticket, "edited", actor, now, f"Edited paragraph {index + 1}", before, text)


def delete_block(ticket: Ticket, index: int, actor: str, now: datetime) -> None:
    """Remove one paragraph, for example an AI claim the rep cannot support."""
    _require_owner(ticket, actor, "Only the assigned representative can edit the reply.")
    if ticket.status == "Resolved":
        raise WorkflowError("This ticket is resolved. Reopen it to reply.")
    if not 0 <= index < len(ticket.draft):
        raise WorkflowError("There is no such paragraph in the draft.")
    block = ticket.draft.pop(index)
    source = f" (cited {block.article_id})" if block.article_id else ""
    _event(ticket, "deleted", actor, now, f"Deleted paragraph {index + 1}{source}", before=_clip(block.text))


def check_closing(ticket: Ticket, words: Sequence[str] | None = None) -> None:
    """Run the rule-based support check on the sign-off. It has no source, so any figure or
    commitment in it needs the rep's confirmation."""
    reasons = support_check.unsupported_wording(ticket.closing, "", words)
    ticket.closing_check = (
        "The sign-off has no source: " + "; ".join(reasons) + ". Confirm it or remove it." if reasons else None
    )
    ticket.closing_confirmed_by = None


def edit_closing(
    ticket: Ticket, text: str, actor: str, now: datetime | None = None, words: Sequence[str] | None = None
) -> None:
    """Change the sign-off. Marks it as human-edited so a handoff will not rewrite it."""
    _require_owner(ticket, actor, "Only the assigned representative can edit the reply.")
    if text != ticket.closing:
        before = ticket.closing
        ticket.closing = text
        ticket.closing_edited = True
        check_closing(ticket, words)
        if now is not None:
            _edit_event(ticket, "edited", actor, now, "Edited the sign-off", before, text)


def confirm_closing(ticket: Ticket, actor: str, now: datetime) -> None:
    _require_owner(ticket, actor, "Only the assigned representative can confirm the sign-off.")
    if not ticket.closing_check:
        raise WorkflowError("The sign-off does not need a confirmation.")
    ticket.closing_check = None
    ticket.closing_confirmed_by = actor
    _event(ticket, "checked", actor, now, "Confirmed the sign-off", after=_clip(ticket.closing))


def set_manual(ticket: Ticket, text: str, actor: str, now: datetime | None = None) -> None:
    """Set the manually written reply used when there is no draft."""
    _require_owner(ticket, actor, "Only the assigned representative can edit the reply.")
    if text != ticket.manual:
        before = ticket.manual
        ticket.manual = text
        if now is not None:
            _edit_event(ticket, "edited", actor, now, "Wrote the reply", before, text)


def mark_rechecked(ticket: Ticket, index: int, actor: str, now: datetime | None = None) -> None:
    """Human confirmation that a claim matches its source (the copy shown to the rep)."""
    _require_owner(ticket, actor, "Only the assigned representative can recheck sources.")
    if not 0 <= index < len(ticket.draft):
        raise WorkflowError("There is no such paragraph in the draft.")
    block = ticket.draft[index]
    block.needs_recheck = False
    block.confirmed_by = actor
    block.confirmed_at = now
    if now is not None:
        source = f" against {block.source_title or block.article_id}" if block.article_id else ""
        status = {"changed": " (changed source)", "missing": " (source no longer in the knowledge base)"}.get(
            block.source_status, ""
        )
        _event(
            ticket, "checked", actor, now, f"Confirmed paragraph {index + 1}{source}{status}",
            after=_clip(block.text),
        )


def check_can_approve(ticket: Ticket, actor: str, team: TeamConfig | None = None) -> None:
    """Owner only, not resolved, and for a restricted inquiry type only with its qualification.

    The supervisor fallback can leave a restricted ticket with someone who lacks the
    qualification (restrictions stay in force): that person coordinates coverage but
    cannot approve the reply.
    """
    _require_owner(ticket, actor, "Only the assigned representative can approve.")
    if ticket.status == "Resolved":
        raise WorkflowError("This ticket is resolved. Reopen it to reply.")
    if team is not None:
        qualification = team.restricted.get(ticket.inquiry)
        owner = team.find_staff(actor)
        if qualification and (owner is None or qualification not in owner.qualifications):
            raise WorkflowError(
                f"Approving a {ticket.inquiry} reply needs the {qualification} qualification. "
                "Hand the ticket off, or ask a supervisor to reassign it, to a qualified rep."
            )


# The knowledge base could not be read at approval (an outage): the snapshot is used as it is.
SOURCE_UNREADABLE = object()


def reverify_sources(
    ticket: Ticket, current: Mapping[str, object], actor: str, now: datetime
) -> list[str]:
    """Compare each cited paragraph's snapshot with the knowledge base as it is now.

    `current` maps article id -> Article, None (not found) or SOURCE_UNREADABLE.
    A changed or missing source marks the paragraph as needing a recheck and returns
    a message per paragraph; the caller saves the ticket and refuses the approval.
    The rep then confirms against the text now shown (or rewrites or deletes the
    paragraph), and approval quotes exactly that text. When the knowledge base
    cannot be read, the snapshot the rep reviewed is used and marked unverified.
    """
    problems: list[str] = []
    for i, b in enumerate(ticket.draft):
        if b.article_id is None:
            continue
        n = i + 1
        art = current.get(b.article_id, SOURCE_UNREADABLE)
        if art is SOURCE_UNREADABLE:
            if b.snapshot is None:
                problems.append(
                    f"Paragraph {n}: the knowledge base could not be reached to load its source. Try again shortly."
                )
            else:
                b.source_status = "unverified"
            continue
        text: str | None = None
        heading = None
        if isinstance(art, Article) and art.audience == "public" and b.passage is not None:
            if 0 <= b.passage < len(art.passages):
                text, heading = art.passages[b.passage].text, art.passages[b.passage].heading
            if b.snapshot is not None and not support_check.same_text(text, b.snapshot):
                # The section may only have moved within the article.
                for j, p in enumerate(art.passages):
                    if support_check.same_text(p.text, b.snapshot):
                        b.passage, text, heading = j, p.text, p.heading
                        break
        if text is None:
            if b.source_status == "missing" and not b.needs_recheck:
                continue  # the rep already confirmed the paragraph against the saved copy
            b.source_status = "missing"
            b.needs_recheck = True
            b.confirmed_by = b.confirmed_at = None
            if b.snapshot is None:
                b.check_note = (
                    "The cited source is no longer in the knowledge base and no copy was saved with this draft. "
                    "Rewrite the paragraph or delete it."
                )
            else:
                b.check_note = (
                    "The cited source is no longer in the knowledge base (or is no longer public). The text shown "
                    "is the copy saved with the draft: confirm the claim still holds, or rewrite or delete it."
                )
            problems.append(f"Paragraph {n}: its source is no longer in the knowledge base.")
            continue
        if b.snapshot is None:
            # Drafted before snapshots were kept: the rep never saw a fixed copy, so ask once.
            b.snapshot, b.source_heading = text, heading
            b.source_title = art.title
            b.source_url = art.url
            b.source_status = "changed"
            b.needs_recheck = True
            b.confirmed_by = b.confirmed_at = None
            b.check_note = (
                "This draft was made before source copies were saved. Confirm the claim against the text shown."
            )
            problems.append(f"Paragraph {n}: confirm the claim against the current source text.")
            continue
        if not support_check.same_text(text, b.snapshot):
            _event(
                ticket, "source", "system", now, f"The source of paragraph {n} changed since the draft",
                before=_clip(b.snapshot), after=_clip(text),
            )
            b.previous_snapshot = b.snapshot
            b.snapshot, b.source_heading, b.source_title, b.source_url = text, heading, art.title, art.url
            b.quotes = [q for q in b.quotes if support_check.is_verbatim(q, text)]
            b.source_status = "changed"
            b.needs_recheck = True
            b.confirmed_by = b.confirmed_at = None
            b.check_note = (
                "The source changed after the draft was made. Compare the claim with the current text, "
                "then confirm, rewrite or delete it."
            )
            problems.append(f"Paragraph {n}: its source changed since the draft.")
            continue
        if b.source_status == "unverified":
            b.source_status = "ok"
    return problems


def approve(
    ticket: Ticket,
    actor: str,
    now: datetime,
    articles: Mapping[str, Article] | None = None,
    team: TeamConfig | None = None,
) -> ApprovedReply:
    """Approve the reply. Nothing is sent here; the caller records the internal note.

    The sources quote the snapshot each paragraph carries: the text the rep reviewed
    and confirmed. `articles` is only used for paragraphs without a snapshot (drafts
    saved before snapshots existed, when called without the service's re-check).
    """
    check_can_approve(ticket, actor, team)
    if any(b.needs_recheck for b in ticket.draft):
        raise WorkflowError("Recheck the flagged claims against their sources before approving.")
    if ticket.draft and ticket.closing_check:
        raise WorkflowError("Confirm or change the sign-off before approving: " + ticket.closing_check)
    if ticket.draft:
        body = "\n\n".join(b.text.strip() for b in ticket.draft)
        if ticket.closing.strip():
            body += "\n\n" + ticket.closing.strip()
    else:
        body = ticket.manual.strip()
    if not body or any(not b.text.strip() for b in ticket.draft):
        raise WorkflowError("Write a complete reply before approving. Delete a paragraph you do not want to send.")

    sources: list[dict] = []
    for b in ticket.draft:
        if b.article_id is None:
            continue
        title, quote, url, heading = b.source_title or "", b.snapshot or "", b.source_url, b.source_heading
        if b.snapshot is None:
            article = (articles or {}).get(b.article_id)
            if article is not None:
                title, url = article.title, article.url
                if b.passage is not None and 0 <= b.passage < len(article.passages):
                    quote = article.passages[b.passage].text
                    heading = article.passages[b.passage].heading
        sources.append(
            {
                "article_id": b.article_id,
                "passage": b.passage,
                "title": title,
                "url": url,
                "heading": heading,
                "quote": quote,
                "supporting": list(b.quotes),
                "status": b.source_status,
                "approved_text": b.text,
                "original_text": b.original_text,
                "confirmed_by": b.confirmed_by,
            }
        )
    reply = ApprovedReply(
        body=body, actor=actor, time=now, sources=sources,
        closing_confirmed_by=ticket.closing_confirmed_by if ticket.draft else None,
    )
    ticket.approved.append(reply)
    if ticket.first_response_at is None:
        ticket.first_response_at = now  # the first-response SLA clock stops here
    ticket.status = "Waiting"
    ticket.draft = []
    ticket.manual = ""
    ticket.closing_check = None
    ticket.closing_confirmed_by = None
    unverified = sum(1 for s in sources if s["status"] == "unverified")
    _event(
        ticket, "approved", actor, now,
        "Approved a reply" + (
            f" ({unverified} source(s) could not be re-read from the knowledge base; quoted as reviewed)"
            if unverified else ""
        ),
    )
    return reply
