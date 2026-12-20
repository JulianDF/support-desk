"""Owner selection (ported from the mock's route function). Pure, no I/O."""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping
from datetime import datetime

from support_desk.models import RouteResult, RoutingFields, Staff, TeamConfig, Ticket
from support_desk.team import is_available


def load_counts(tickets: Iterable[Ticket]) -> dict[str, int]:
    """Active workload per person: Open tickets owned, plus handoffs waiting for their acceptance.

    Waiting tickets (a reply was approved; the customer has the next move) are not active
    work and are left out. A pending handoff counts for the recipient as well as for the
    owner, who stays accountable until it is accepted.
    """
    counts: dict[str, int] = {}
    for t in tickets:
        if t.status == "Open":
            counts[t.owner] = counts.get(t.owner, 0) + 1
        if t.pending is not None and t.status != "Resolved" and t.pending.to_id != t.owner:
            counts[t.pending.to_id] = counts.get(t.pending.to_id, 0) + 1
    return counts


def waiting_counts(tickets: Iterable[Ticket]) -> dict[str, int]:
    """Waiting tickets per owner (shown next to the active workload, not part of it)."""
    counts: dict[str, int] = {}
    for t in tickets:
        if t.status == "Waiting":
            counts[t.owner] = counts.get(t.owner, 0) + 1
    return counts


def handles(team: TeamConfig, staff: Staff, inquiry: str) -> bool:
    """The person may own this inquiry type: the qualification for a restricted type, else the type."""
    qualification = team.restricted.get(inquiry)
    if qualification:
        return qualification in staff.qualifications
    return inquiry in staff.inquiries


def eligible_staff(
    team: TeamConfig,
    priority: str,
    fields: RoutingFields,
    specialist: bool,
    now: datetime,
) -> tuple[list[Staff], list[str]]:
    """Everyone who meets the requirements (before workload), and the requirement reasons."""
    eligible: list[Staff] = [
        s
        for s in team.staff
        if is_available(team, s, now) and fields.language in s.languages
    ]
    why: list[str] = []

    qualification = team.restricted.get(fields.inquiry)
    if qualification:
        eligible = [s for s in eligible if qualification in s.qualifications]
        why.append(
            team.restricted_reasons.get(qualification)
            or f"Holds the {qualification} qualification"
        )
    else:
        eligible = [
            s
            for s in eligible
            if fields.inquiry in s.inquiries and fields.skill in s.skills
        ]
        if specialist:
            eligible = [s for s in eligible if s.specialist]
            why.append("Specialist handoff requested")
        rule = escalation_rule(team, fields.tier, priority)
        if rule is not None:
            eligible = [s for s in eligible if s.on_call]
            why.append(f"{rule.tier} {rule.priority} · on-call competency required")
    return eligible, why


def escalation_rule(team: TeamConfig, tier: str, priority: str):
    """The escalation rule for this tier and priority, or None."""
    return next((r for r in team.escalation if r.tier == tier and r.priority == priority), None)


def route(
    team: TeamConfig,
    load: Mapping[str, int],
    ticket_owner: str | None,
    priority: str,
    fields: RoutingFields,
    specialist: bool,
    now: datetime,
    active: Collection[str] | None = None,
) -> RouteResult:
    """Pick the owner. Eligibility is decided first; workload only orders the eligible.

    `active`, when given, is the set of staff ids with an active login account (live mode
    with accounts in use). Only they are chosen: a person without an account could not
    work on the ticket. When none of the eligible people has one, the supervisor fallback
    is used, so a supervisor sees the ticket and can arrange coverage.
    """
    eligible, why = eligible_staff(team, priority, fields, specialist, now)
    if active is not None:
        eligible = [s for s in eligible if s.id in active]

    candidates = [s for s in eligible if s.id != ticket_owner]
    candidates.sort(key=lambda s: (load.get(s.id, 0), s.id))
    if candidates:
        best = candidates[0]
        why.extend(
            [
                f"{fields.language} language match",
                f"On shift · {best.shift}" if best.shift else "On shift",
                "Lowest active workload among eligible recipients",
            ]
        )
        return RouteResult(person=best, why=why, fallback=False)
    return fallback_supervisor(team, fields, now, active)


def fallback_supervisor(
    team: TeamConfig, fields: RoutingFields, now: datetime, active: Collection[str] | None = None
) -> RouteResult:
    """Nobody is eligible: a supervisor coordinates coverage.

    The choice is deterministic: on shift first, then with an active account (when
    accounts are in use), then holding what the ticket needs (the qualification of a
    restricted type, or the inquiry type), then speaking the language, then the order
    of `fallback_supervisors` (the first listed; when nobody is on shift, the last listed). Restrictions
    stay in force: a supervisor without the
    qualification cannot approve a reply on a restricted type (see workflow).
    """
    supervisors = [team.get_staff(sid) for sid in team.fallback_supervisors]

    def rank(item: tuple[int, Staff]) -> tuple:
        order, s = item
        on_shift = is_available(team, s, now)
        return (
            not on_shift,
            active is not None and s.id not in active,
            not handles(team, s, fields.inquiry),
            fields.language not in s.languages,
            order if on_shift else -order,  # list order; when nobody is on shift, the last listed
        )

    chosen = min(enumerate(supervisors), key=rank)[1]
    why = [
        "No alternate representative matches all requirements",
        "Supervisor coordinates qualified coverage; restrictions remain in force",
    ]
    if not is_available(team, chosen, now):
        why.append("No supervisor is on shift")
    return RouteResult(person=chosen, why=why, fallback=True)
