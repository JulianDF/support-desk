"""Team file validation and shift availability."""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import yaml

from support_desk.models import Staff
from support_desk.team import TeamConfigError, is_available, load_team, parse_shift, parse_team

EXAMPLE = Path(__file__).parent.parent / "config" / "team.example.yaml"


@pytest.fixture
def raw():
    return yaml.safe_load(EXAMPLE.read_text())


def test_example_loads():
    team = load_team(EXAMPLE)
    assert len(team.staff) == 7
    assert team.default_skill("Technical") == "Integrations"


def test_missing_file():
    with pytest.raises(TeamConfigError):
        load_team("/nonexistent/team.yaml")


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d["staff"].append(deepcopy(d["staff"][0])),  # duplicate id
        lambda d: d.update(fallback_supervisors=["nobody"]),
        lambda d: d.update(fallback_supervisors=[]),
        lambda d: d.update(default_tier="Platinum"),
        lambda d: d["restricted"].update({"Unknown": "x"}),
        lambda d: d["sla_targets"]["Gold"].pop("P4"),
        lambda d: d.update(timezone="Mars/Olympus"),
        lambda d: d["staff"][0].update(inquiries=["Nope"]),
        lambda d: d["escalation"].append({"tier": "Gold", "priority": "P9"}),
        lambda d: d["staff"][0].update(surprise=1),
    ],
)
def test_invalid_config_rejected(raw, mutate):
    mutate(raw)
    with pytest.raises(TeamConfigError):
        parse_team(raw)


def at(h, m=0, tz="UTC"):
    return datetime(2026, 1, 12, h, m, tzinfo=ZoneInfo(tz))


def test_inside_and_outside_shift():
    team = load_team(EXAMPLE)
    s = Staff(id="x", name="X", shift="09:00-17:00")
    assert is_available(team, s, at(9, 0))
    assert is_available(team, s, at(16, 59))
    assert not is_available(team, s, at(17, 0))
    assert not is_available(team, s, at(8, 59))


def test_shift_uses_team_timezone(raw):
    raw["timezone"] = "Europe/Berlin"
    team = parse_team(raw)
    s = Staff(id="x", name="X", shift="10:00-19:00")
    # 08:30 UTC in January is 09:30 in Berlin: outside; 09:30 UTC is 10:30: inside
    assert not is_available(team, s, at(8, 30))
    assert is_available(team, s, at(9, 30))


def test_available_false_overrides_shift():
    team = load_team(EXAMPLE)
    s = Staff(id="x", name="X", shift="09:00-17:00", available=False)
    assert not is_available(team, s, at(12))


def test_no_shift_is_always_on():
    team = load_team(EXAMPLE)
    assert is_available(team, Staff(id="x", name="X"), at(3))


def test_en_dash_and_overnight_shift():
    assert parse_shift("10:00–19:00") == (600, 1140)  # minutes since local midnight
    team = load_team(EXAMPLE)
    s = Staff(id="x", name="X", shift="22:00-06:00")
    assert is_available(team, s, at(23))
    assert is_available(team, s, at(5))
    assert not is_available(team, s, at(12))


def test_invalid_shift():
    with pytest.raises(TeamConfigError):
        parse_shift("lunchtime")


@pytest.mark.parametrize(
    "shift", ["9am-5pm", "9:00-17:00", "09:00-25:00", "24:00-08:00", "09:00-09:00", "09:00:00-17:00"]
)
def test_malformed_shift_is_rejected_when_the_team_file_loads(raw, shift):
    # Before: these passed loading and then raised in routing on every ingest.
    raw["staff"][0]["shift"] = shift
    with pytest.raises(TeamConfigError) as exc:
        parse_team(raw)
    assert raw["staff"][0]["id"] in str(exc.value) and "shift" in str(exc.value)


def test_shift_may_end_at_24_00():
    raw_team = load_team(EXAMPLE)
    s = Staff(id="x", name="X", shift="00:00-24:00")
    assert parse_shift("18:00-24:00") == (1080, 1440)
    assert all(is_available(raw_team, s, at(h)) for h in (0, 12, 23))
    late = Staff(id="y", name="Y", shift="18:00-24:00")
    assert is_available(raw_team, late, at(23)) and not is_available(raw_team, late, at(12))


def test_priority_guidance_must_name_known_priorities(raw):
    raw["priority_guidance"] = {"P1": "Down.", "P9": "Nope."}
    with pytest.raises(TeamConfigError):
        parse_team(raw)
    raw["priority_guidance"] = {"P1": "Down."}
    assert parse_team(raw).priority_guidance == {"P1": "Down."}


def test_example_and_demo_have_priority_guidance():
    from demo.seed import load_team as demo_team

    assert set(load_team(EXAMPLE).priority_guidance) == {"P1", "P2", "P3", "P4"}
    assert set(demo_team().priority_guidance) == {"P1", "P2", "P3", "P4"}
