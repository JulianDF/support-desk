"""Owner selection (ported from the mock's route function). Pure, no I/O."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime

from support_desk.models import RouteResult, RoutingFields, Staff, TeamConfig, Ticket
from support_desk.team import is_available


def load_counts(tickets: Iterable[Ticket]) -> dict[str, int]:
    """Count each person's tickets that are not Resolved."""
    counts: dict[str, int] = {}
    for t in tickets:
        if t.status != "Resolved":
            counts[t.owner] = counts.get(t.owner, 0) + 1
    return counts


def route(
    team: TeamConfig,
    load: Mapping[str, int],
    ticket_owner: str | None,
    priority: str,
    fields: RoutingFields,
    specialist: bool,
    now: datetime,
) -> RouteResult:
    """Pick the owner. Eligibility is decided first; workload only orders the eligible."""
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
        for rule in team.escalation:
            if rule.tier == fields.tier and rule.priority == priority:
                eligible = [s for s in eligible if s.on_call]
                why.append(f"{rule.tier} {rule.priority} · on-call competency required")
                break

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

    supervisors = [team.get_staff(sid) for sid in team.fallback_supervisors]
    chosen = next((s for s in supervisors if is_available(team, s, now)), supervisors[-1])
    return RouteResult(
        person=chosen,
        why=[
            "No alternate representative matches all requirements",
            "Supervisor coordinates qualified coverage; restrictions remain in force",
        ],
        fallback=True,
    )
