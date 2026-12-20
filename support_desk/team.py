"""Load and validate the team and routing file (spec section 3)."""

from __future__ import annotations

import re
from datetime import datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

from support_desk.models import Staff, TeamConfig


class TeamConfigError(ValueError):
    """The team file is missing, unreadable or invalid."""


def parse_team(data: dict) -> TeamConfig:
    """Validate an already-parsed mapping."""
    try:
        return TeamConfig.model_validate(data)
    except ValueError as exc:
        raise TeamConfigError(str(exc)) from exc


def load_team(path: str | Path) -> TeamConfig:
    """Read a YAML team file and return the validated configuration."""
    p = Path(path)
    if not p.is_file():
        raise TeamConfigError(f"Team file not found: {p}")
    try:
        data = yaml.safe_load(p.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise TeamConfigError(f"Team file is not valid YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise TeamConfigError("Team file must contain a mapping.")
    return parse_team(data)


_HHMM = re.compile(r"^\d{2}:\d{2}$")


def _shift_minutes(text: str, *, allow_24: bool) -> int:
    text = text.strip()
    if allow_24 and text == "24:00":
        return 24 * 60
    if not _HHMM.match(text):
        raise ValueError(text)
    t = time.fromisoformat(text)  # raises ValueError for 25:00 and the like
    return t.hour * 60 + t.minute


def parse_shift(shift: str) -> tuple[int, int]:
    """Parse "HH:MM-HH:MM" (a hyphen or an en dash) into minutes since local midnight.

    The end may be 24:00, as in the SLA calendar. An end before the start crosses midnight.
    """
    parts = shift.replace("\u2013", "-").replace("\u2014", "-").split("-")
    if len(parts) != 2:
        raise TeamConfigError(f"Invalid shift {shift!r}: use HH:MM-HH:MM, for example 09:00-17:00")
    try:
        start = _shift_minutes(parts[0], allow_24=False)
        end = _shift_minutes(parts[1], allow_24=True)
    except ValueError as exc:
        raise TeamConfigError(
            f"Invalid shift {shift!r}: use HH:MM-HH:MM with a 24-hour clock, for example 09:00-17:00 "
            "(the end may be 24:00)"
        ) from exc
    if start == end:
        raise TeamConfigError(
            f"Invalid shift {shift!r}: start and end are the same; for a full day use 00:00-24:00 "
            "or leave the shift out"
        )
    return start, end


def working_days(team: TeamConfig, staff: Staff) -> set[int]:
    """Weekdays (Monday = 0) the person works.

    The person's own `days` when set; otherwise the open days of the business-hours
    calendar when the team file has one; otherwise every day (the behaviour of team
    files written before `days` existed).
    """
    from support_desk.rules.sla import DAYS, calendar_of

    if staff.days is not None:
        return {DAYS.index(d) for d in staff.days}
    cal = calendar_of(team)
    if cal is not None:
        return {day for day, ranges in cal.items() if ranges}
    return set(range(7))


def is_available(team: TeamConfig, staff: Staff, now: datetime) -> bool:
    """True when `available` is not false and `now` falls inside one of the person's shifts.

    `now` is converted to the team timezone, as the SLA calendar does; a naive `now`
    is read as already being in that timezone. A shift counts on the person's working
    days (see `working_days`) and not on the team calendar's holidays (only when a
    business-hours calendar is configured, as for the SLA). A shift that ends before
    it starts crosses midnight and belongs to the day it starts on.
    """
    if not staff.available:
        return False
    tz = ZoneInfo(team.timezone)
    local = now.astimezone(tz) if now.tzinfo else now
    day = local.date()
    if staff.shift:
        current = local.hour * 60 + local.minute
        start, end = parse_shift(staff.shift)
        if start <= end:
            if not start <= current < end:
                return False
        elif current < end:
            day -= timedelta(days=1)  # the early part of a shift that started yesterday
        elif current < start:
            return False
    from support_desk.rules.sla import calendar_of

    if day.weekday() not in working_days(team, staff):
        return False
    if calendar_of(team) is not None and day in team.holidays:
        return False
    return True
