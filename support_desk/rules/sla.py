"""Response deadlines.

Without `business_hours` in the team file, time is wall-clock minutes since the
ticket arrived. With it, only minutes inside the weekly calendar (in the team
timezone, minus holidays) count. The calendar is evaluated per local day, so a
daylight-saving change simply makes that day's open interval shorter or longer
in real time.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from support_desk.models import TeamConfig, Ticket

DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
SEARCH_DAYS = 3660  # due_at gives up after about ten years without enough open time

# weekday index (Monday = 0) -> sorted (start, end) in minutes since local midnight
Calendar = dict[int, list[tuple[int, int]]]


def _minutes(text: str, *, allow_24: bool) -> int:
    text = text.strip()
    if allow_24 and text == "24:00":
        return 24 * 60
    try:
        t = time.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"business_hours: invalid time {text!r}") from exc
    if len(text) != 5:
        raise ValueError(f"business_hours: use HH:MM, got {text!r}")
    return t.hour * 60 + t.minute


def parse_calendar(business_hours: dict[str, list[str]] | None, holidays: list[date] | None = None) -> Calendar | None:
    """Validate the calendar and return it as minutes per weekday; None when not configured.

    Raises ValueError for unknown day keys, bad times, empty or overlapping ranges,
    ranges that cross midnight (split them across two days), or a calendar with no open time.
    """
    if business_hours is None:
        if holidays:
            raise ValueError("holidays need business_hours")
        return None
    cal: Calendar = {i: [] for i in range(7)}
    for key, ranges in business_hours.items():
        day = str(key).lower()
        if day not in DAYS:
            raise ValueError(f"business_hours: unknown day {key!r} (use {', '.join(DAYS)})")
        if ranges is None:
            ranges = []
        if not isinstance(ranges, list):
            raise ValueError(f"business_hours.{day} must be a list of ranges")
        parsed: list[tuple[int, int]] = []
        for rng in ranges:
            parts = str(rng).replace("–", "-").replace("—", "-").split("-")
            if len(parts) != 2:
                raise ValueError(f"business_hours.{day}: invalid range {rng!r}")
            start, end = _minutes(parts[0], allow_24=False), _minutes(parts[1], allow_24=True)
            if end <= start:
                raise ValueError(
                    f"business_hours.{day}: range {rng!r} must end after it starts "
                    "(to span midnight, end the day at 24:00 and start the next day at 00:00)"
                )
            parsed.append((start, end))
        parsed.sort()
        for (_, e1), (s2, _) in zip(parsed, parsed[1:], strict=False):
            if s2 < e1:
                raise ValueError(f"business_hours.{day}: ranges overlap")
        cal[DAYS.index(day)] = parsed
    if not any(cal.values()):
        raise ValueError("business_hours has no open time")
    return cal


def calendar_of(team: TeamConfig) -> Calendar | None:
    """The team's parsed business-hours calendar, or None when it has none (cached)."""
    if team._sla_calendar is None:
        team._sla_calendar = parse_calendar(team.business_hours, team.holidays) or False
    return team._sla_calendar or None


_calendar = calendar_of


def _at(day: date, minute: int, tz: ZoneInfo) -> datetime:
    """Local wall time on `day` as a UTC instant, so differences are real elapsed time across DST changes."""
    h, m = divmod(minute, 60)
    if h == 24:
        local = datetime.combine(day + timedelta(days=1), time(0, 0), tzinfo=tz)
    else:
        local = datetime.combine(day, time(h, m), tzinfo=tz)
    return local.astimezone(UTC)


def _intervals(team: TeamConfig, cal: Calendar, day: date) -> Iterator[tuple[datetime, datetime]]:
    """Open intervals of one local day as aware datetimes (compared as instants)."""
    if day in team.holidays:
        return
    tz = ZoneInfo(team.timezone)
    for s, e in cal[day.weekday()]:
        yield _at(day, s, tz), _at(day, e, tz)


def _open_seconds(team: TeamConfig, cal: Calendar, start: datetime, end: datetime) -> float:
    """Seconds between start and end (start <= end) that fall inside business hours."""
    tz = ZoneInfo(team.timezone)
    start, end = start.astimezone(UTC), end.astimezone(UTC)
    total = 0.0
    day, last = start.astimezone(tz).date(), end.astimezone(tz).date()
    while day <= last:
        for s, e in _intervals(team, cal, day):
            lo, hi = max(s, start), min(e, end)
            if hi > lo:
                total += (hi - lo).total_seconds()
        day += timedelta(days=1)
    return total


def clock_stop(ticket: Ticket, now: datetime) -> datetime:
    """The first-response clock runs until the first approved reply, then stops."""
    if ticket.first_response_at is not None and ticket.first_response_at < now:
        return ticket.first_response_at
    return now


def elapsed_minutes(ticket: Ticket, now: datetime, team: TeamConfig | None = None) -> int:
    """Whole minutes between arrival and `now` (or the first response, if earlier); business
    minutes only when the team has a calendar."""
    now = clock_stop(ticket, now)
    cal = _calendar(team) if team is not None else None
    if cal is None:
        return int((now - ticket.created_at).total_seconds() // 60)
    if now < ticket.created_at:
        return int(-_open_seconds(team, cal, now, ticket.created_at) // 60)
    return int(_open_seconds(team, cal, ticket.created_at, now) // 60)


def deadline_minutes(team: TeamConfig, ticket: Ticket, now: datetime) -> int:
    """Minutes left to first response; negative once the target is missed. After the first
    response the value is frozen at what was left when it was approved."""
    return team.sla_targets[ticket.tier][ticket.priority] - elapsed_minutes(ticket, now, team)


def due_at(team: TeamConfig, ticket: Ticket) -> datetime | None:
    """The instant the response target runs out.

    Wall-clock: arrival plus the target. With business hours: walks the calendar day by day
    from arrival. Returns None only if no open time is found within about ten years.
    """
    remaining = timedelta(minutes=team.sla_targets[ticket.tier][ticket.priority])
    cal = _calendar(team)
    if cal is None:
        return ticket.created_at + remaining
    if remaining <= timedelta(0):
        return ticket.created_at
    tz = ZoneInfo(team.timezone)
    created = ticket.created_at.astimezone(UTC)
    day = created.astimezone(tz).date()
    for _ in range(SEARCH_DAYS):
        for s, e in _intervals(team, cal, day):
            lo = max(s, created)
            if e <= lo:
                continue
            if e - lo >= remaining:
                return lo + remaining
            remaining -= e - lo
        day += timedelta(days=1)
    return None


def refresh_breach(team: TeamConfig, ticket: Ticket, now: datetime) -> bool:
    """Set `sla_breached` when the deadline is negative. It never goes back to false.

    A ticket answered in time is never marked later: the clock stops at the first response.
    """
    if deadline_minutes(team, ticket, now) < 0:
        ticket.sla_breached = True
    return ticket.sla_breached


def rebase(team: TeamConfig, ticket: Ticket, now: datetime) -> int:
    """Recompute the deadline after a priority or tier change.

    Elapsed time is measured from the original arrival, and breach evidence is kept.
    """
    refresh_breach(team, ticket, now)
    return deadline_minutes(team, ticket, now)
