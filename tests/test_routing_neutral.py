"""Routing against the neutral example team: nothing depends on demo names."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from support_desk.models import RoutingFields
from support_desk.rules.routing import route
from support_desk.team import load_team

NOW = datetime(2026, 1, 12, 12, 0, tzinfo=ZoneInfo("UTC"))  # inside every shift
EXAMPLE = Path(__file__).parent.parent / "config" / "team.example.yaml"


@pytest.fixture
def team():
    return load_team(EXAMPLE)


def f(inquiry="Technical", skill="Integrations", language="English", tier="Silver"):
    return RoutingFields(inquiry=inquiry, skill=skill, language=language, tier=tier)


def pick(team, fields, load=None, owner=None, priority="P3", specialist=False, now=NOW):
    return route(team, load or {}, owner, priority, fields, specialist, now)


def test_workload_orders_only_the_eligible(team):
    # agent-1 is heavily loaded but the only eligible Spanish speaker with the skill besides specialist-1
    load = {"agent-1": 9, "agent-2": 1, "specialist-1": 0}
    assert pick(team, f(), load).person.id == "specialist-1"
    # a lighter person who lacks the language never wins
    load = {"agent-1": 5, "agent-2": 0}
    assert pick(team, f(language="Spanish", skill="Integrations"), load).person.id == "specialist-1"


def test_restricted_requires_qualification(team):
    r = pick(team, f("Billing", "Invoices"), {"agent-1": 0})
    assert r.person.id == "billing-1"
    assert r.why[0] == "Trained billing specialist"
    r = pick(team, f("Access", "Sign-in"))
    assert r.person.id == "access-1"
    assert r.why[0] == "Holds the access qualification"
    assert pick(team, f("Complaint", "Complaint")).person.id == "manager-1"


def test_escalation_requires_on_call(team):
    r = pick(team, f(tier="Gold"), priority="P1")
    assert r.person.id == "specialist-1"
    assert "Gold P1 · on-call competency required" in r.why
    # not escalated for P2
    assert pick(team, f(tier="Gold"), {"specialist-1": 5}, priority="P2").person.id == "agent-1"


def test_escalation_does_not_apply_to_restricted_types(team):
    r = pick(team, f("Billing", "Invoices", tier="Gold"), priority="P1")
    assert r.person.id == "billing-1"
    assert not r.fallback


def test_specialist_request(team):
    r = pick(team, f(), {"specialist-1": 9}, specialist=True)
    assert r.person.id == "specialist-1"
    assert "Specialist handoff requested" in r.why


def test_current_owner_is_excluded(team):
    r = pick(team, f(), owner="agent-1")
    assert r.person.id != "agent-1"


def test_fallback_order_first_available_supervisor(team):
    r = pick(team, f(language="French"))
    assert r.fallback and r.person.id == "lead-1"
    # lead-1 shift ends 15:00; at 15:30 manager-1 is also off (16:00 end) -> manager-1 still on
    late = datetime(2026, 1, 12, 15, 30, tzinfo=ZoneInfo("UTC"))
    assert pick(team, f(language="French"), now=late).person.id == "manager-1"
    # nobody on shift: the last listed supervisor is used regardless
    night = datetime(2026, 1, 12, 22, 0, tzinfo=ZoneInfo("UTC"))
    r = pick(team, f(language="French"), now=night)
    assert r.fallback and r.person.id == "manager-1"


def test_unavailable_override_removes_person(team):
    team.get_staff("billing-1").available = False
    r = pick(team, f("Billing", "Invoices"))
    assert r.fallback


def test_eligibility_before_load_for_restricted(team):
    # even with billing-1 carrying every ticket, nobody else is allowed
    r = pick(team, f("Billing", "Invoices"), {"billing-1": 50, "agent-1": 0})
    assert r.person.id == "billing-1"
