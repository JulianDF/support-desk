"""Load and validate the team and routing file (spec section 3)."""

from __future__ import annotations

from datetime import datetime, time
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


def parse_shift(shift: str) -> tuple[time, time]:
    """Parse "HH:MM-HH:MM" (a hyphen or an en dash)."""
    parts = shift.replace("–", "-").replace("—", "-").split("-")
    if len(parts) != 2:
        raise TeamConfigError(f"Invalid shift: {shift!r}")
    try:
        start = time.fromisoformat(parts[0].strip())
        end = time.fromisoformat(parts[1].strip())
    except ValueError as exc:
        raise TeamConfigError(f"Invalid shift: {shift!r}") from exc
    return start, end


def is_available(team: TeamConfig, staff: Staff, now: datetime) -> bool:
    """True when `available` is not false and `now` falls inside the shift.

    `now` is converted to the team timezone; a naive `now` is read as already
    being in that timezone. A shift that ends before it starts crosses midnight.
    """
    if not staff.available:
        return False
    if not staff.shift:
        return True
    tz = ZoneInfo(team.timezone)
    local = now.astimezone(tz) if now.tzinfo else now
    current = local.time().replace(second=0, microsecond=0)
    start, end = parse_shift(staff.shift)
    if start <= end:
        return start <= current < end
    return current >= start or current < end
