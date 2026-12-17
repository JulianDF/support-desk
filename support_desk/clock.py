"""Clocks: the real one, or a frozen one (demo mode freezes time at a snapshot)."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo


class SystemClock:
    frozen = False

    def now(self) -> datetime:
        return datetime.now(timezone.utc)


class FrozenClock:
    frozen = True

    def __init__(self, at: datetime):
        if at.tzinfo is None:
            raise ValueError("A frozen clock needs a timezone-aware time.")
        self._at = at

    @classmethod
    def from_snapshot(cls, path: str | Path) -> "FrozenClock":
        """Read {"now": ISO time} from a JSON snapshot file."""
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls(datetime.fromisoformat(data["now"]))

    def now(self) -> datetime:
        return self._at


def label(now: datetime, tz: str, frozen: bool) -> str:
    """Display text for the clock, in the team timezone."""
    local = now.astimezone(ZoneInfo(tz))
    text = local.strftime("%a %d %b %Y, %H:%M") + f" ({tz})"
    return f"Clock frozen at {text}" if frozen else text
