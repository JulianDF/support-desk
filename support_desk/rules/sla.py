"""Response deadlines. Wall-clock minutes since the ticket arrived."""

from __future__ import annotations

from datetime import datetime

from support_desk.models import TeamConfig, Ticket


def elapsed_minutes(ticket: Ticket, now: datetime) -> int:
    """Whole minutes between arrival and `now`."""
    return int((now - ticket.created_at).total_seconds() // 60)


def deadline_minutes(team: TeamConfig, ticket: Ticket, now: datetime) -> int:
    """Minutes left to first response; negative once the target is missed."""
    return team.sla_targets[ticket.tier][ticket.priority] - elapsed_minutes(ticket, now)


def refresh_breach(team: TeamConfig, ticket: Ticket, now: datetime) -> bool:
    """Set `sla_breached` when the deadline is negative. It never goes back to false."""
    if deadline_minutes(team, ticket, now) < 0:
        ticket.sla_breached = True
    return ticket.sla_breached


def rebase(team: TeamConfig, ticket: Ticket, now: datetime) -> int:
    """Recompute the deadline after a priority or tier change.

    Elapsed time is measured from the original arrival, and breach evidence is kept.
    """
    refresh_breach(team, ticket, now)
    return deadline_minutes(team, ticket, now)
