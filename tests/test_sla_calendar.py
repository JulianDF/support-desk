"""Business-hours SLA: calendar validation, elapsed time, due_at."""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import yaml

from support_desk.models import Ticket
from support_desk.rules import sla
from support_desk.team import TeamConfigError, load_team, parse_team

EXAMPLE = Path(__file__).parent.parent / "config" / "team.example.yaml"
BERLIN = ZoneInfo("Europe/Berlin")
WEEK = {d: ["09:00-18:00"] for d in ("mon", "tue", "wed", "thu", "fri")}


def make_team(hours=WEEK, holidays=(), tz="Europe/Berlin"):
    raw = yaml.safe_load(EXAMPLE.read_text())
    raw["timezone"] = tz
    raw.pop("business_hours", None)
    raw.pop("holidays", None)
    if hours is not None:
        raw["business_hours"] = deepcopy(hours)
        raw["holidays"] = list(holidays)
    return parse_team(raw)


def ticket(team, created: datetime, tier="Gold", priority="P1") -> Ticket:
    return Ticket(
        id="T-1", external_id="E-1", subject="s", preview="p", customer_name="c", customer_email="c@x.test",
        inquiry="General", skill="Product questions", language="English", tier=tier, priority=priority,
        owner="agent-1", created_at=created,
    )


def local(y, mo, d, h, mi=0):
    return datetime(y, mo, d, h, mi, tzinfo=BERLIN)


# 2026-12-14 is a Monday.
def test_no_calendar_is_wall_clock():
    team = make_team(None)
    t = ticket(team, local(2026, 12, 18, 17))  # Friday evening
    now = local(2026, 12, 19, 17)
    assert sla.elapsed_minutes(t, now, team) == 24 * 60
    assert sla.deadline_minutes(team, t, now) == 60 - 24 * 60
    assert sla.due_at(team, t) == local(2026, 12, 18, 18)


def test_same_day_span():
    team = make_team()
    t = ticket(team, local(2026, 12, 14, 10))
    assert sla.elapsed_minutes(t, local(2026, 12, 14, 12, 30), team) == 150


def test_overnight_counts_only_open_minutes():
    team = make_team()
    t = ticket(team, local(2026, 12, 14, 17))  # Monday 17:00
    # 1 h on Monday + 1 h on Tuesday morning
    assert sla.elapsed_minutes(t, local(2026, 12, 15, 10), team) == 120


def test_weekend_is_skipped():
    team = make_team()
    t = ticket(team, local(2026, 12, 18, 17))  # Friday 17:00
    assert sla.elapsed_minutes(t, local(2026, 12, 21, 10), team) == 120  # Friday 1 h + Monday 1 h


def test_arrival_outside_hours_starts_at_next_opening():
    team = make_team()
    t = ticket(team, local(2026, 12, 19, 11))  # Saturday
    assert sla.elapsed_minutes(t, local(2026, 12, 21, 8), team) == 0
    assert sla.elapsed_minutes(t, local(2026, 12, 21, 9, 30), team) == 30
    assert sla.due_at(team, t) == local(2026, 12, 21, 10)  # Gold P1 = 60 min


def test_holiday_is_closed():
    team = make_team(holidays=["2026-12-15"])
    t = ticket(team, local(2026, 12, 14, 17))
    assert sla.elapsed_minutes(t, local(2026, 12, 15, 17), team) == 60
    assert sla.elapsed_minutes(t, local(2026, 12, 16, 10), team) == 120


def test_multiple_ranges_and_missing_day_closed():
    team = make_team({"mon": ["09:00-12:00", "13:00-17:00"]})
    t = ticket(team, local(2026, 12, 14, 11))
    assert sla.elapsed_minutes(t, local(2026, 12, 14, 14), team) == 120  # 1 h before lunch, 1 h after
    assert sla.elapsed_minutes(t, local(2026, 12, 15, 11), team) == 300  # rest of Monday; Tuesday closed


def test_midnight_spanning_via_two_days():
    team = make_team({"mon": ["22:00-24:00"], "tue": ["00:00-06:00"]})
    t = ticket(team, local(2026, 12, 14, 23))
    assert sla.elapsed_minutes(t, local(2026, 12, 15, 1), team) == 120


def test_dst_spring_forward_day_is_one_hour_shorter():
    # Europe/Berlin changed to summer time on 2026-03-29 (Sunday): 02:00 became 03:00.
    team = make_team({"sun": ["00:00-24:00"]})
    t = ticket(team, local(2026, 3, 29, 0))
    assert sla.elapsed_minutes(t, local(2026, 3, 30, 0), team) == 23 * 60
    team = make_team({"sun": ["01:00-05:00"]})
    t = ticket(team, local(2026, 3, 29, 0))
    assert sla.elapsed_minutes(t, local(2026, 3, 29, 6), team) == 3 * 60


def test_dst_fall_back_day_is_one_hour_longer():
    # Berlin returned to winter time on 2026-10-25: 03:00 became 02:00.
    team = make_team({"sun": ["00:00-24:00"]})
    t = ticket(team, datetime(2026, 10, 24, 22, 0, tzinfo=ZoneInfo("UTC")))  # Sun 00:00 local
    assert sla.elapsed_minutes(t, local(2026, 10, 26, 0), team) == 25 * 60


def test_due_at_matches_deadline_minutes():
    team = make_team({**WEEK, "sat": ["10:00-12:00"]}, holidays=["2026-12-24"])
    created = [local(2026, 12, 14, 9), local(2026, 12, 18, 17, 30), local(2026, 12, 20, 12), local(2026, 12, 23, 17)]
    for c in created:
        for tier, pr in [("Gold", "P1"), ("Silver", "P2"), ("Bronze", "P3"), ("Gold", "P4")]:
            t = ticket(team, c, tier, pr)
            due = sla.due_at(team, t)
            assert due is not None
            assert sla.deadline_minutes(team, t, due) == 0
            assert sla.deadline_minutes(team, t, due + timedelta(days=3)) < 0
            assert sla.deadline_minutes(team, t, due - timedelta(minutes=1)) == 1


def test_due_at_across_dst_matches_elapsed():
    team = make_team({d: ["09:00-18:00"] for d in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")})
    t = ticket(team, local(2026, 3, 28, 17), "Silver", "P2")  # 480 min target spans the DST night
    due = sla.due_at(team, t)
    assert sla.deadline_minutes(team, t, due) == 0


def test_breach_is_sticky_and_rebase_keeps_original_arrival():
    team = make_team()
    t = ticket(team, local(2026, 12, 14, 9))
    assert sla.refresh_breach(team, t, local(2026, 12, 14, 11)) is True  # 120 > 60
    assert sla.refresh_breach(team, t, local(2026, 12, 14, 9, 5)) is True
    t2 = ticket(team, local(2026, 12, 14, 9))
    t2.priority = "P2"
    assert sla.rebase(team, t2, local(2026, 12, 14, 11)) == 240 - 120


def test_many_tickets_over_long_spans_is_fast():
    team = make_team()
    t = ticket(team, local(2024, 1, 1, 9))
    for _ in range(200):
        sla.elapsed_minutes(t, local(2026, 12, 14, 9), team)


@pytest.mark.parametrize(
    "hours, holidays",
    [
        ({"funday": ["09:00-17:00"]}, []),
        ({"mon": ["9-17"]}, []),
        ({"mon": ["09:00"]}, []),
        ({"mon": ["17:00-09:00"]}, []),
        ({"mon": ["09:00-12:00", "11:00-13:00"]}, []),
        ({"mon": "09:00-17:00"}, []),
        ({"mon": ["09:00-25:00"]}, []),
        ({"mon": []}, []),
        ({}, []),
    ],
)
def test_malformed_calendars_are_rejected(hours, holidays):
    with pytest.raises(TeamConfigError):
        make_team(hours, holidays)


def test_bad_holiday_and_holidays_without_calendar():
    with pytest.raises(TeamConfigError):
        make_team(WEEK, ["not-a-date"])
    raw = yaml.safe_load(EXAMPLE.read_text())
    raw.pop("business_hours", None)
    raw["holidays"] = ["2026-12-25"]
    with pytest.raises(TeamConfigError):
        parse_team(raw)


def test_example_file_has_no_active_calendar_and_loads():
    assert load_team(EXAMPLE).business_hours is None
