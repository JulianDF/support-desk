"""The 14 checks of reference/check-workflows.cjs, ported one for one against the demo data."""

from __future__ import annotations

import pytest

from demo.seed import load_articles, load_snapshot, load_team, seed_tickets
from support_desk.models import RoutingFields
from support_desk.rules import sla
from support_desk.rules.routing import load_counts, route
from support_desk.rules.workflow import (
    WorkflowError,
    accept_handoff,
    approve,
    request_handoff,
)

NOW = load_snapshot()[0]
FIELDS = RoutingFields(
    inquiry="Technical support", skill="API & webhooks", language="English", tier="Enterprise"
)


@pytest.fixture
def team():
    return load_team()


@pytest.fixture
def tickets():
    return seed_tickets()


def get(tickets, tid):
    return next(t for t in tickets if t.id == tid)


def do_route(team, tickets, ticket, fields=FIELDS, specialist=False):
    return route(team, load_counts(tickets), ticket.owner, ticket.priority, fields, specialist, NOW)


def test_01_every_seed_ticket_has_valid_owner(team, tickets):
    assert len(tickets) == 10
    ids = {s.id for s in team.staff}
    assert all(t.owner in ids for t in tickets)


def test_02_load_considered_only_after_eligibility(team, tickets):
    t = get(tickets, "NF-2051")
    assert do_route(team, tickets, t).person.id == "yuki"
    spanish = FIELDS.model_copy(update={"language": "Spanish"})
    assert do_route(team, tickets, t, spanish).person.id == "diego"


def test_03_specialist_handoff_chooses_diego(team, tickets):
    t = get(tickets, "NF-2051")
    assert do_route(team, tickets, t, specialist=True).person.id == "diego"


def test_04_restricted_roles(team, tickets):
    t = get(tickets, "NF-2051")
    billing = FIELDS.model_copy(update={"inquiry": "Billing", "skill": "Billing"})
    access = FIELDS.model_copy(update={"inquiry": "Account access", "skill": "Identity & access"})
    complaint = FIELDS.model_copy(update={"inquiry": "Complaint", "skill": "Complaint"})
    assert do_route(team, tickets, t, billing).person.id == "renata"
    assert do_route(team, tickets, t, access).person.id == "ben"
    assert do_route(team, tickets, t, complaint).person.id == "dana"


def test_05_enterprise_p1_uses_on_call(team, tickets):
    t = get(tickets, "NF-2051")
    t.priority = "P1"
    assert do_route(team, tickets, t).person.id == "diego"


def test_06_missing_coverage_falls_back_to_supervisor(team, tickets):
    t = get(tickets, "NF-2051")
    r = do_route(team, tickets, t, FIELDS.model_copy(update={"language": "French"}), True)
    assert r.person.id == "marcus"
    assert r.fallback is True


def test_07_handoff_request_preserves_owner_and_categories(team, tickets):
    t = get(tickets, "NF-2051")
    load = load_counts(tickets)
    request_handoff(team, load, t, FIELDS, True, "Review webhook", "rosa", NOW)
    assert t.owner == "rosa"
    assert t.inquiry == "Customer support"
    assert t.pending.to_id == "diego"
    with pytest.raises(WorkflowError, match="already pending"):
        request_handoff(team, load, t, FIELDS, True, "", "rosa", NOW)


def test_08_only_recipient_accepts_and_edits_preserved(team, tickets):
    t = get(tickets, "NF-2051")
    t.draft[0].text = "Human correction"
    request_handoff(team, load_counts(tickets), t, FIELDS, True, "Review webhook", "rosa", NOW)
    with pytest.raises(WorkflowError, match="requested recipient"):
        accept_handoff(team, t, "yuki", NOW)
    accept_handoff(team, t, "diego", NOW)
    assert t.owner == "diego"
    assert t.reassigned_by == "rosa"
    assert t.inquiry == "Technical support"
    assert t.pending is None
    assert t.draft[0].text == "Human correction"
    assert len(t.history) == 2
    assert t.closing.endswith("Diego")


def test_09_non_owners_cannot_approve_or_hand_off(team, tickets):
    t = get(tickets, "NF-2051")
    with pytest.raises(WorkflowError, match="assigned representative"):
        approve(t, "diego", NOW)
    with pytest.raises(WorkflowError, match="current owner"):
        request_handoff(team, load_counts(tickets), t, FIELDS, True, "", "diego", NOW)


def test_10_edited_claims_block_approval_until_rechecked(tickets):
    t = get(tickets, "NF-2051")
    t.draft[0].needs_recheck = True
    with pytest.raises(WorkflowError, match="Recheck"):
        approve(t, "rosa", NOW)
    assert t.approved == []
    t.draft[0].needs_recheck = False
    articles = {a.id: a for a in load_articles()}
    reply = approve(t, "rosa", NOW, articles)
    assert "idempotency" in reply.body
    assert t.status == "Waiting"
    assert len(t.approved) == 1
    assert len(reply.sources) == 2
    assert reply.sources[0]["quote"]


def test_11_empty_blocked_manual_allowed(tickets):
    t = get(tickets, "NF-2046")
    with pytest.raises(WorkflowError, match="complete reply"):
        approve(t, "rosa", NOW)
    t.manual = "I am arranging a specialist review. Please keep the pipeline paused."
    reply = approve(t, "rosa", NOW)
    assert reply.body == t.approved[0].body
    assert len(t.approved) == 1


def test_12_sla_rebase_keeps_breach_evidence(team, tickets):
    t = get(tickets, "NF-2037")
    assert sla.deadline_minutes(team, t, NOW) == -60
    assert t.sla_breached is True
    t.priority = "P2"
    assert sla.rebase(team, t, NOW) == 120
    assert t.sla_breached is True
    assert sla.elapsed_minutes(t, NOW) == 120


def test_13_resolved_cannot_approve_or_hand_off(team, tickets):
    t = get(tickets, "NF-2051")
    t.status = "Resolved"
    with pytest.raises(WorkflowError, match="resolved"):
        approve(t, "rosa", NOW)
    with pytest.raises(WorkflowError, match="Reopen"):
        request_handoff(team, load_counts(tickets), t, FIELDS, True, "", "rosa", NOW)


def test_14_every_citation_resolves(tickets):
    articles = {a.id: a for a in load_articles()}
    for t in tickets:
        for b in t.draft:
            assert b.article_id in articles
            assert articles[b.article_id].passages[b.passage].text
