"""Supervisor reassignment, needs-attention flags, shifts by weekday, the first-response clock,
tier and language checks, write-back (changed fields only, serialised, retried) and workload.

Several tests port the proof-of-concept scripts of the 2026-12-18 review (H6, M6, M8 to M12
and the low items on resolve, on-call and workload).
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
import yaml
from fastapi.testclient import TestClient

from support_desk.accounts import Accounts
from support_desk.config import load_settings
from support_desk.intake import IntakeWorker
from support_desk.models import Account, Classification, RoutingFields, Staff
from support_desk.rules import sla
from support_desk.rules.routing import load_counts, route
from support_desk.rules.workflow import WorkflowError
from support_desk.service import Desk, InvalidField
from support_desk.store import Store
from support_desk.team import is_available, load_team, parse_team
from support_desk.web.app import create_app
from tests.fakes import (
    EXAMPLE_TEAM,
    NOW,
    FakeCRM,
    FakeKB,
    FakeModel,
    FakeTicketing,
    FixedClock,
    incoming,
    map_ticketing_accounts,
)

UTC = ZoneInfo("UTC")


@pytest.fixture
def team():
    return load_team(EXAMPLE_TEAM)


def make_desk(team, store=None, clock=None, **kw):
    if store is None:
        store = Store("sqlite://")
        store.create_all()
    args = dict(
        ticketing=FakeTicketing(),
        crm=FakeCRM({"pat@example.test": Account(id="ACC-1", company="Example Co", tier="Gold")}),
        kb=FakeKB(),
        model=FakeModel(),
        crm_retry_delays=(),
    )
    args.update(kw)
    return Desk(team=team, store=store, clock=clock or FixedClock(), **args)


def classification(inquiry="Technical", skill="Integrations", priority="P2", language="English", confidence=95):
    return Classification(inquiry=inquiry, skill=skill, priority=priority, language=language, confidence=confidence)


def codes(desk, t) -> list[str]:
    return [f["code"] for f in desk.view(t)["attention"]]


TECH = RoutingFields(inquiry="Technical", skill="Integrations", language="English", tier="Gold")


# ------------------------------------------------------------- H6: supervisor reassign


async def test_supervisor_reassigns_at_once_with_reason_in_history(team):
    desk = make_desk(team)
    t = await desk.ingest(incoming())
    previous = t.owner
    t = await desk.reassign(t.id, None, None, "Owner is off sick today", "lead-1")
    assert t.owner != previous and t.pending is None
    event = t.history[-1]
    assert (event.type, event.actor, event.from_id, event.to_id) == ("reassigned", "lead-1", previous, t.owner)
    assert event.text == "Owner is off sick today"
    assert t.reassigned_by == "lead-1"
    assert "Reassigned by Lead One: Owner is off sick today" in t.assigned_why
    assert t.closing.endswith(team.get_staff(t.owner).first_name)


async def test_reassign_to_a_named_eligible_rep(team):
    desk = make_desk(team)
    t = await desk.ingest(incoming())
    other = "agent-2" if t.owner != "agent-2" else "agent-1"
    preview = desk.reassign_preview(t.id, None, other, "manager-1")
    assert preview.person.id == other and "Chosen by a supervisor" in preview.why
    t = await desk.reassign(t.id, None, other, "Balancing the queue", "manager-1")
    assert t.owner == other


async def test_reassign_refuses_an_ineligible_rep_and_non_supervisors(team):
    desk = make_desk(team)
    t = await desk.ingest(incoming())
    with pytest.raises(WorkflowError, match="does not meet the requirements"):
        await desk.reassign(t.id, None, "billing-1", "try", "lead-1")
    with pytest.raises(WorkflowError, match="Only a supervisor"):
        await desk.reassign(t.id, None, None, "covering", "agent-2")
    with pytest.raises(WorkflowError, match="Only a supervisor"):
        desk.reassign_preview(t.id, None, None, "agent-2")
    with pytest.raises(WorkflowError, match="Give a reason"):
        await desk.reassign(t.id, None, None, "   ", "lead-1")
    t = await desk.resolve(t.id, t.owner)
    with pytest.raises(WorkflowError, match="resolved"):
        await desk.reassign(t.id, None, None, "covering", "lead-1")


async def test_reassign_cancels_a_pending_handoff_with_a_history_entry(team):
    desk = make_desk(team)
    t = await desk.ingest(incoming())
    fields = TECH.model_copy(update={"skill": "Reporting"})
    t = await desk.request_handoff(t.id, fields, True, "Needs reporting", t.owner)
    to = t.pending.to_id
    t = await desk.reassign(t.id, None, None, "Owner left for the day", "lead-1")
    assert t.pending is None
    cancelled = [e for e in t.history if e.type == "cancelled"]
    assert cancelled and cancelled[-1].actor == "lead-1" and cancelled[-1].to_id == to


async def test_owner_removed_from_team_file_is_flagged_and_a_supervisor_can_move_it(team):
    # poc1 section 3: nobody could move a ticket whose owner was away or removed.
    desk = make_desk(team)
    t = await desk.ingest(incoming())
    owner = t.owner
    data = yaml.safe_load(EXAMPLE_TEAM.read_text())
    data["staff"] = [s for s in data["staff"] if s["id"] != owner]
    desk2 = make_desk(parse_team(data), store=desk.store)
    t = desk2.get_ticket(t.id)
    assert "owner_removed" in codes(desk2, t)
    assert desk2.view(t)["sync_warning"]
    with pytest.raises(WorkflowError, match="Only the current owner"):
        await desk2.request_handoff(t.id, TECH, False, "x", "lead-1")
    t = await desk2.reassign(t.id, None, None, "Left the team", "lead-1")
    assert t.owner != owner and "owner_removed" not in codes(desk2, t)


async def test_unavailable_owner_is_flagged_not_rerouted(team):
    desk = make_desk(team)
    t = await desk.ingest(incoming())
    team.get_staff(t.owner).available = False
    t = desk.get_ticket(t.id)
    assert "owner_unavailable" in codes(desk, t)
    assert desk.get_ticket(t.id).owner == t.owner  # never re-routed silently


async def test_routing_prefers_staff_with_an_active_account(team):
    store = Store("sqlite://")
    store.create_all()
    accounts = Accounts(store, [s.id for s in team.staff], "admin")
    accounts.create("agent-two", "password-123456", "agent-2")
    accounts.create("lead", "password-123456", "lead-1")
    desk = make_desk(team, store=store)
    assert desk.active_staff() == {"agent-2", "lead-1"}
    t = await desk.ingest(incoming())
    assert t.owner == "agent-2"  # agent-1 and specialist-1 are eligible but cannot log in
    # Nobody eligible has an account: the supervisor fallback with an account takes it.
    billing = make_desk(team, store=store, model=FakeModel(classification("Billing", "Invoices", "P3")))
    t2 = await billing.ingest(incoming("EXT-2"))
    assert t2.owner == "lead-1" and t2.assigned_fallback  # billing-1 has no account


async def test_owner_without_an_active_account_is_flagged(team):
    store = Store("sqlite://")
    store.create_all()
    desk = make_desk(team, store=store)
    t = await desk.ingest(incoming())
    assert codes(desk, t) == []  # no rep accounts at all: accounts are not in use
    accounts = Accounts(store, [s.id for s in team.staff], "admin")
    accounts.create("someone", "password-123456", "lead-1")
    assert "owner_no_account" in codes(desk, desk.get_ticket(t.id))


def test_demo_mode_ignores_accounts_for_routing(team):
    desk = make_desk(team, demo=True)
    assert desk.active_staff() is None


# ------------------------------------------------------------- M9: fallback and approval


async def test_unqualified_fallback_owner_cannot_approve_a_restricted_reply(team):
    # poc1 section 5: a Billing ticket in Spanish fell to a supervisor who then approved it.
    desk = make_desk(team, model=FakeModel(classification("Billing", "Invoices", "P3", "Spanish")))
    t = await desk.ingest(incoming())
    assert t.owner in team.fallback_supervisors and t.assigned_fallback
    assert {"fallback", "unqualified"} <= set(codes(desk, t))
    if not t.draft:
        t = await desk.save_draft(t.id, [], None, "Here is your refund.", t.owner)
    with pytest.raises(WorkflowError, match="needs the billing qualification"):
        await desk.approve(t.id, t.owner)
    assert desk.get_ticket(t.id).status == "Open"


def test_fallback_prefers_an_on_shift_qualified_supervisor(team):
    complaint = RoutingFields(inquiry="Complaint", skill="Complaint", language="Spanish", tier="Gold")
    r = route(team, {}, None, "P3", complaint, False, NOW)
    assert r.fallback and r.person.id == "manager-1"  # lead-1 is listed first but lacks the qualification
    late = datetime(2026, 1, 12, 15, 30, tzinfo=UTC)  # lead-1 off shift, manager-1 on
    french = TECH.model_copy(update={"language": "French"})
    assert route(team, {}, None, "P3", french, False, late).person.id == "manager-1"
    early = datetime(2026, 1, 12, 7, 30, tzinfo=UTC)  # only lead-1 is on shift: on shift beats qualified
    r = route(team, {}, None, "P3", complaint, False, early)
    assert r.person.id == "lead-1"
    assert route(team, {}, None, "P3", complaint, False, early).person.id == "lead-1"  # deterministic


async def test_fallback_flag_clears_after_a_reassignment(team):
    desk = make_desk(team, model=FakeModel(classification("Billing", "Invoices", "P3", "Spanish")))
    t = await desk.ingest(incoming())
    t = await desk.reassign(
        t.id, t.fields.model_copy(update={"language": "English"}), "billing-1", "Customer also writes English",
        "lead-1",
    )
    assert t.owner == "billing-1" and codes(desk, t) == []


# ------------------------------------------------------------- M10: weekdays and holidays


def calendar_team(**staff_days):
    data = yaml.safe_load(EXAMPLE_TEAM.read_text())
    data["business_hours"] = {d: ["09:00-17:00"] for d in ("mon", "tue", "wed", "thu", "fri")}
    data["holidays"] = ["2026-01-14"]
    for s in data["staff"]:
        s.pop("days", None)
        if s["id"] in staff_days:
            s["days"] = staff_days[s["id"]]
    return parse_team(data)


def test_shift_follows_the_calendar_days_and_holidays():
    # poc1 section 6: a rep counted as on shift on a Saturday holiday.
    team = calendar_team()
    agent = team.get_staff("agent-1")
    assert is_available(team, agent, datetime(2026, 1, 12, 12, tzinfo=UTC))  # Monday
    assert not is_available(team, agent, datetime(2026, 1, 17, 12, tzinfo=UTC))  # Saturday
    assert not is_available(team, agent, datetime(2026, 1, 14, 12, tzinfo=UTC))  # Wednesday, a holiday


def test_own_days_override_the_calendar_and_holidays_still_apply():
    team = calendar_team(**{"agent-1": ["sat", "wed"]})
    agent = team.get_staff("agent-1")
    assert is_available(team, agent, datetime(2026, 1, 17, 12, tzinfo=UTC))
    assert not is_available(team, agent, datetime(2026, 1, 12, 12, tzinfo=UTC))
    assert not is_available(team, agent, datetime(2026, 1, 14, 12, tzinfo=UTC))


def test_without_a_calendar_every_day_counts_unless_days_are_set():
    data = yaml.safe_load(EXAMPLE_TEAM.read_text())
    for s in data["staff"]:
        s.pop("days", None)
    data["holidays"] = []
    team = parse_team(data)
    assert is_available(team, team.get_staff("agent-2"), datetime(2026, 1, 17, 12, tzinfo=UTC))  # Saturday
    team.get_staff("agent-2").days = ["mon"]
    assert not is_available(team, team.get_staff("agent-2"), datetime(2026, 1, 17, 12, tzinfo=UTC))


def test_overnight_shift_belongs_to_the_day_it_starts():
    team = calendar_team()
    night = Staff(id="n", name="N", shift="22:00-06:00", days=["fri"])
    assert is_available(team, night, datetime(2026, 1, 16, 23, tzinfo=UTC))  # Friday night
    assert is_available(team, night, datetime(2026, 1, 17, 3, tzinfo=UTC))  # Saturday early: Friday's shift
    assert not is_available(team, night, datetime(2026, 1, 18, 3, tzinfo=UTC))  # Sunday early: Saturday's


def test_days_use_the_team_timezone():
    data = yaml.safe_load(EXAMPLE_TEAM.read_text())
    data["timezone"] = "Pacific/Auckland"
    for s in data["staff"]:
        s.pop("days", None)
    team = parse_team(data)
    s = Staff(id="x", name="X", days=["sat"])
    # Friday 12:00 UTC is Saturday 01:00 in Auckland.
    assert is_available(team, s, datetime(2026, 1, 16, 12, tzinfo=UTC))


def test_invalid_days_are_refused():
    data = yaml.safe_load(EXAMPLE_TEAM.read_text())
    data["staff"][0]["days"] = ["monday"]
    with pytest.raises(ValueError, match="days"):
        parse_team(data)


# ------------------------------------------------------------- M8: first-response clock


async def test_answered_in_time_is_never_breached_later(team):
    # poc1 section 2.
    clock = FixedClock()
    desk = make_desk(team, clock=clock)
    t = await desk.ingest(incoming())
    t = await desk.approve(t.id, t.owner)
    assert t.first_response_at == NOW
    clock.at = NOW + timedelta(hours=5)
    [t] = desk.list_tickets()
    v = desk.view(t)
    assert not t.sla_breached and v["deadline_minutes"] == team.sla_targets["Gold"]["P2"] and v["sla_met"] is True
    assert "attention" in v and v["attention"] == []
    # A second approval later does not move the first-response time.
    t = await desk.reopen(t.id, t.owner)
    t = await desk.save_draft(t.id, [], None, "A follow-up.", t.owner)
    t = await desk.approve(t.id, t.owner)
    assert t.first_response_at == NOW


async def test_late_first_response_is_recorded_as_a_breach_at_approval(team):
    clock = FixedClock()
    desk = make_desk(team, clock=clock)
    t = await desk.ingest(incoming())
    clock.at = NOW + timedelta(hours=5)  # past the 240-minute target, never polled
    t = await desk.approve(t.id, t.owner)
    assert t.sla_breached and desk.view(t)["sla_met"] is False


def test_tickets_saved_before_the_change_still_load(team):
    doc = {
        "id": "T-1", "external_id": "T-1", "subject": "s", "preview": "p", "customer_name": "c",
        "customer_email": "c@example.test", "inquiry": "Technical", "skill": "Integrations",
        "language": "English", "tier": "Gold", "priority": "P2", "status": "Waiting", "owner": "agent-1",
        "created_at": NOW.isoformat(),
        "approved": [
            {"body": "b", "actor": "agent-1", "time": (NOW + timedelta(minutes=5)).isoformat(), "sources": []}
        ],
    }
    from support_desk.models import Ticket

    t = Ticket.model_validate(doc)
    assert t.first_response_at == NOW + timedelta(minutes=5) and t.synced == {}
    assert sla.deadline_minutes(team, t, NOW + timedelta(days=3)) == 240 - 5


# ------------------------------------------------------------- M12: tier and language


async def test_tier_change_needs_a_reason_is_recorded_and_flagged(team):
    # poc1 section 8: the tier was lowered (Gold 240 to Bronze 720 minutes) with no record.
    desk = make_desk(team)
    t = await desk.ingest(incoming())
    lower = TECH.model_copy(update={"skill": "Reporting", "tier": "Bronze"})
    with pytest.raises(WorkflowError, match="reason for changing the plan"):
        await desk.request_handoff(t.id, lower, True, "", t.owner)
    t = await desk.request_handoff(t.id, lower, True, "Customer downgraded last week", t.owner)
    t = await desk.accept_handoff(t.id, t.pending.to_id)
    tier = [e for e in t.history if e.type == "tier"]
    assert tier and (tier[-1].before, tier[-1].after) == ("Gold", "Bronze")
    assert tier[-1].text == "Customer downgraded last week"
    assert "tier_lowered" in codes(desk, t)


async def test_supervisor_tier_change_is_recorded_and_not_flagged(team):
    desk = make_desk(team)
    t = await desk.ingest(incoming())
    t = await desk.reassign(t.id, TECH.model_copy(update={"tier": "Bronze"}), None, "Contract ended", "lead-1")
    assert t.tier == "Bronze" and t.tier_reviewed_by == "lead-1"
    assert [e for e in t.history if e.type == "tier"][-1].actor == "lead-1"
    assert "tier_lowered" not in codes(desk, t)


async def test_unknown_tier_and_language_are_refused(team):
    desk = make_desk(team)
    t = await desk.ingest(incoming())
    with pytest.raises(InvalidField, match="Nobody on the team answers"):
        desk.route_preview(t.id, TECH.model_copy(update={"language": "Esperanto!!"}), False)
    with pytest.raises(InvalidField, match="Unknown plan tier"):
        await desk.request_handoff(t.id, TECH.model_copy(update={"tier": "Platinum"}), False, "x", t.owner)
    # The team's spelling is applied.
    t = await desk.request_handoff(
        t.id, TECH.model_copy(update={"language": "spanish", "skill": "Integrations"}), False, "", t.owner
    )
    assert t.pending.fields.language == "Spanish"


# ------------------------------------------------------------- M6: write-back


async def test_only_changed_fields_are_written(team):
    map_ticketing_accounts(team)
    desk = make_desk(team)
    t = await desk.ingest(incoming())
    assert desk.ticketing.updates[-1] == {
        "id": "EXT-1", "owner": f"acc-{t.owner}", "inquiry": "Technical", "priority": "P2",
    }
    # Someone changes the priority in the ticketing system; an unrelated app change must not undo it.
    fields = TECH.model_copy(update={"skill": "Reporting"})
    t = await desk.request_handoff(t.id, fields, True, "Needs reporting", t.owner)
    to = t.pending.to_id
    t = await desk.accept_handoff(t.id, to)
    assert desk.ticketing.updates[-1] == {"id": "EXT-1", "owner": f"acc-{to}", "inquiry": None, "priority": None}
    n = len(desk.ticketing.updates)
    await desk.confirm_routing(t.id, t.owner)  # nothing changed in the synced fields
    assert len(desk.ticketing.updates) == n
    t = await desk.set_priority(t.id, "P1", t.owner)
    assert desk.ticketing.updates[-1] == {"id": "EXT-1", "owner": None, "inquiry": None, "priority": "P1"}
    assert t.synced == {"owner": f"acc-{to}", "inquiry": "Technical", "priority": "P1"}


async def test_owner_without_ticketing_id_shows_a_sync_warning(team):
    desk = make_desk(team)
    t = await desk.ingest(incoming())
    warning = desk.view(t)["sync_warning"]
    assert warning and "external_ids" in warning
    map_ticketing_accounts(team)
    assert desk.view(t)["sync_warning"] is None
    assert make_desk(team, demo=True).view(t)["sync_warning"] is None


class SlowTicketing(FakeTicketing):
    def __init__(self):
        super().__init__()
        self.in_flight = 0
        self.overlap = False

    async def update_ticket(self, external_id, **kw):
        self.in_flight += 1
        self.overlap = self.overlap or self.in_flight > 1
        await asyncio.sleep(0.01)
        self.in_flight -= 1
        await super().update_ticket(external_id, **kw)


async def test_write_backs_are_serialised_per_ticket_and_the_last_state_wins(team):
    map_ticketing_accounts(team)
    desk = make_desk(team, ticketing=SlowTicketing())
    t = await desk.ingest(incoming())
    await asyncio.gather(desk.set_priority(t.id, "P1", t.owner), desk.set_priority(t.id, "P3", t.owner))
    final = desk.get_ticket(t.id)
    assert not desk.ticketing.overlap
    assert desk.ticketing.updates[-1]["priority"] == final.priority
    assert final.synced["priority"] == final.priority


class FlakyTicketing(FakeTicketing):
    """Fails the first `failures` updates."""

    def __init__(self, failures: int):
        super().__init__()
        self.failures = failures
        self.calls = 0

    async def update_ticket(self, external_id, **kw):
        self.calls += 1
        if self.calls <= self.failures:
            raise RuntimeError("ticketing unavailable")
        await super().update_ticket(external_id, **kw)


async def test_failed_write_back_is_retried_in_the_background(team):
    desk = make_desk(team, ticketing=FlakyTicketing(failures=2))  # the intake write and one retry fail
    worker = IntakeWorker(desk, sync_backoff=(0.0, 0.0, 0.0))
    t = await desk.ingest(incoming())
    await worker.drain_sync()
    t = desk.get_ticket(t.id)
    assert t.sync_error is None and t.synced.get("inquiry") == "Technical"
    assert desk.ticketing.calls == 3
    assert [e.text for e in t.history if e.type == "sync"][-1].startswith("Ticketing update succeeded")


async def test_retry_gives_up_after_the_bounded_attempts(team, caplog):
    desk = make_desk(team)
    worker = IntakeWorker(desk, sync_backoff=(0.0, 0.0))
    desk.ticketing.fail_updates = True
    t = await desk.ingest(incoming())
    await worker.drain_sync()
    assert desk.get_ticket(t.id).sync_error  # still visible on the ticket
    assert any("Gave up retrying the write-back" in r.message for r in caplog.records)
    assert len([e for e in desk.get_ticket(t.id).history if e.type == "sync"]) == 1  # no history spam


async def test_failed_write_backs_are_picked_up_at_start(team):
    desk = make_desk(team)
    desk.ticketing.fail_updates = True
    t = await desk.ingest(incoming())  # no worker attached: the failure stays on the ticket
    desk.ticketing.fail_updates = False
    restarted = make_desk(team, store=desk.store, ticketing=desk.ticketing)
    worker = IntakeWorker(restarted, sync_backoff=(0.0,))
    worker.start()
    await worker.drain_sync()
    assert restarted.get_ticket(t.id).sync_error is None


# ------------------------------------------------------------- low items


async def test_resolving_cancels_a_pending_handoff_and_accept_is_refused(team):
    # poc1 section 4: a handoff could be accepted on a resolved ticket.
    desk = make_desk(team)
    t = await desk.ingest(incoming())
    t = await desk.request_handoff(t.id, TECH.model_copy(update={"skill": "Reporting"}), True, "reporting", t.owner)
    to = t.pending.to_id
    t = await desk.resolve(t.id, t.owner)
    assert t.pending is None and t.history[-2].type == "cancelled" and t.history[-1].type == "resolved"
    with pytest.raises(WorkflowError):
        await desk.accept_handoff(t.id, to)


async def test_accept_on_a_resolved_ticket_is_refused_by_the_rule(team):
    from support_desk.rules import workflow

    desk = make_desk(team)
    t = await desk.ingest(incoming())
    t = await desk.request_handoff(t.id, TECH.model_copy(update={"skill": "Reporting"}), True, "", t.owner)
    t.status = "Resolved"  # an older ticket resolved before resolve cancelled handoffs
    with pytest.raises(WorkflowError, match="resolved"):
        workflow.accept_handoff(team, t, t.pending.to_id, NOW)


async def test_raising_to_p1_on_an_escalation_tier_flags_the_on_call_rule(team):
    # poc1 section 10.
    desk = make_desk(team)
    t = await desk.ingest(incoming())
    assert not team.get_staff(t.owner).on_call
    t = await desk.set_priority(t.id, "P1", t.owner)
    assert t.owner != "specialist-1" and "escalation" in codes(desk, t)
    preview = desk.route_preview(t.id, t.fields, False)
    assert preview.person.on_call


def test_workload_leaves_out_waiting_and_counts_incoming_handoffs(team):
    from support_desk.models import Handoff, Ticket

    def ticket(i, owner, status="Open", pending_to=None):
        t = Ticket(
            id=f"T{i}", external_id=f"T{i}", subject="s", preview="p", customer_name="c",
            customer_email="c@x.test", inquiry="Technical", skill="Integrations", language="English",
            tier="Gold", priority="P2", status=status, owner=owner, created_at=NOW,
        )
        if pending_to:
            t.pending = Handoff(from_id=owner, to_id=pending_to, fields=t.fields, specialist=False, note="",
                                time=NOW, why=[], fallback=False)
        return t

    tickets = [
        ticket(1, "agent-1"), ticket(2, "agent-1", "Waiting"), ticket(3, "agent-1", "Resolved"),
        ticket(4, "agent-2", pending_to="agent-1"),
    ]
    assert load_counts(tickets) == {"agent-1": 2, "agent-2": 1}
    store = Store("sqlite://")
    store.create_all()
    with store.transaction() as tx:
        for t in tickets:
            tx.save(t)
    with store.transaction() as tx:
        assert tx.load_counts() == {"agent-1": 2, "agent-2": 1}


async def test_state_queue_caps_resolved_and_skips_their_clock(team):
    desk = make_desk(team)
    for i in range(5):
        t = await desk.ingest(incoming(f"EXT-{i}"))
        if i < 4:
            await desk.resolve(t.id, t.owner)
    tickets, total = desk.queue(resolved_limit=2)
    assert total == 4 and len(tickets) == 3
    assert sum(1 for t in tickets if t.status != "Resolved") == 1
    resolved = next(t for t in tickets if t.status == "Resolved")
    v = desk.view(resolved)
    assert v["deadline_minutes"] is None and v["due_at"] is None and v["sla_target_minutes"] is not None


# ------------------------------------------------------------- API


@pytest.fixture
def demo_client(tmp_path):
    settings = load_settings(
        {"SUPPORT_DESK_MODE": "demo", "DATABASE_URL": "sqlite://", "SUPPORT_DESK_BRAND_DIR": str(tmp_path / "brand")}
    )
    c = TestClient(create_app(settings))
    r = c.post("/login", data={"username": "admin", "password": "admin"}, follow_redirects=False)
    assert r.status_code == 303
    return c


def as_(client, staff_id):
    assert client.post("/api/me", json={"staff_id": staff_id}).status_code == 200


def test_api_supervisor_reassign_and_preview(demo_client):
    c = demo_client
    as_(c, "rosa")
    r = c.post("/api/tickets/NF-2051/reassign", json={"reason": "covering"})
    assert r.status_code == 409 and "Only a supervisor" in r.json()["error"]
    as_(c, "marcus")
    r = c.post("/api/tickets/NF-2051/reassign-preview", json={})
    assert r.status_code == 200 and r.json()["person"]["id"] != "rosa"
    to = r.json()["person"]["id"]
    r = c.post("/api/tickets/NF-2051/reassign", json={"reason": ""})
    assert r.status_code == 409 and "reason" in r.json()["error"]
    r = c.post("/api/tickets/NF-2051/reassign", json={"reason": "Rosa is off sick"})
    assert r.status_code == 200, r.text
    t = r.json()
    assert t["owner"] == to and t["history"][-1]["type"] == "reassigned" and t["history"][-1]["actor"] == "marcus"


def test_api_unknown_language_is_422(demo_client):
    c = demo_client
    as_(c, "rosa")
    fields = {
        "inquiry": "Technical support", "skill": "API & webhooks", "language": "Esperanto!!", "tier": "Enterprise",
    }
    r = c.post("/api/tickets/NF-2051/route-preview", json={"fields": fields})
    assert r.status_code == 422 and "Esperanto" in r.json()["error"]
    r = c.post("/api/tickets/NF-2051/handoff", json={"fields": {**fields, "tier": "Gold"}, "note": "x"})
    assert r.status_code == 422


def test_api_state_reports_attention_resolved_total_and_waiting(demo_client, monkeypatch):
    c = demo_client
    desk = c.app.state.desk

    def boom():
        raise AssertionError("the state poll must not list every ticket")

    monkeypatch.setattr(desk, "list_tickets", boom)
    s = c.get("/api/state").json()
    assert s["resolved_total"] == 0
    assert all("attention" in t and "sync_warning" in t and "sla_met" in t for t in s["tickets"])
    assert all(t["attention"] == [] for t in s["tickets"])  # the authored demo tickets need no supervisor
    assert {"load", "waiting"} <= set(s["team"]["staff"][0])


def test_database_from_an_earlier_version_gets_the_new_columns_filled(tmp_path):
    """A tickets table without pending_to / sync_error is upgraded at start, from the documents."""
    from sqlalchemy import text

    from support_desk.models import Handoff, Ticket

    url = f"sqlite:///{tmp_path / 'old.db'}"
    t = Ticket(
        id="T1", external_id="T1", subject="s", preview="p", customer_name="c", customer_email="c@x.test",
        inquiry="Technical", skill="Integrations", language="English", tier="Gold", priority="P2",
        owner="agent-1", created_at=NOW, sync_error="Ticketing update failed",
    )
    t.pending = Handoff(from_id="agent-1", to_id="agent-2", fields=t.fields, specialist=False, note="", time=NOW,
                        why=[], fallback=False)
    old = Store(url)
    with old.engine.begin() as conn:  # the ticket table as an earlier release created it
        conn.execute(text(
            "CREATE TABLE tickets (id VARCHAR(64) PRIMARY KEY, external_id VARCHAR(128) UNIQUE, owner VARCHAR(64), "
            "status VARCHAR(16), created_at DATETIME, doc JSON, sla_breached BOOLEAN NOT NULL DEFAULT 0, "
            "version INTEGER NOT NULL DEFAULT 1)"
        ))
        conn.execute(
            text(
                "INSERT INTO tickets (id, external_id, owner, status, created_at, doc) "
                "VALUES (:i, :e, :o, :s, :c, :d)"
            ),
            {"i": t.id, "e": t.external_id, "o": t.owner, "s": t.status, "c": NOW.isoformat(),
             "d": t.model_dump_json()},
        )
    old.dispose()
    store = Store(url)
    store.create_all()
    with store.transaction() as tx:
        assert tx.load_counts() == {"agent-1": 1, "agent-2": 1}
        assert tx.sync_error_ids() == ["T1"]
