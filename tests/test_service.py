"""Intake pipeline and use cases, with fakes and the neutral example team."""

from __future__ import annotations

import pytest

from support_desk.models import Account, Classification, DraftBlock, RoutingFields, SearchHit
from support_desk.rules.workflow import WorkflowError
from support_desk.service import ActorRequired, Desk
from support_desk.store import Store
from support_desk.team import load_team
from tests.fakes import (
    ARTICLE,
    EXAMPLE_TEAM,
    FakeCRM,
    FakeKB,
    FakeModel,
    FakeTicketing,
    FixedClock,
    incoming,
    map_ticketing_accounts,
)


@pytest.fixture
def team():
    return load_team(EXAMPLE_TEAM)


def make_desk(team, **kw):
    store = Store("sqlite://")
    store.create_all()
    args = dict(
        ticketing=FakeTicketing(),
        crm=FakeCRM({"pat@example.test": Account(id="ACC-1", company="Example Co", tier="Gold")}),
        kb=FakeKB(),
        model=FakeModel(),
    )
    args.update(kw)
    return Desk(team=team, store=store, clock=FixedClock(), **args)


async def test_ingest_assigns_owner_with_reasons_and_writes_back(team):
    desk = make_desk(team)
    t = await desk.ingest(incoming())
    assert t.owner in {s.id for s in team.staff}
    assert t.assigned_why[0] == "Trusted account ACC-1 · Gold"
    assert t.assigned_why[1].startswith("AI suggested Technical · Integrations")
    assert t.tier == "Gold" and t.priority == "P2" and t.confidence == 92
    assert not t.needs_review
    assert [e.type for e in t.history] == ["assigned"]
    assert desk.ticketing.updates == [
        {"id": "EXT-1", "owner": None, "inquiry": "Technical", "priority": "P2"}
    ]
    assert len(t.draft) == 1 and t.draft[0].article_id == "A-1" and not t.unsupported


async def test_owner_always_assigned_even_without_any_match(team):
    # The language declared by the ticketing system is trusted; nobody on the team covers it.
    desk = make_desk(team, model=FakeModel(Classification(
        inquiry="Technical", skill="Integrations", priority="P3", language="Klingon", confidence=95,
    )))
    t = await desk.ingest(incoming(language="Klingon"))
    assert t.owner == team.fallback_supervisors[0]
    assert "No alternate representative matches all requirements" in t.assigned_why


async def test_unknown_model_language_falls_back_and_flags_review(team):
    # A language suggested by the model is validated against the team's languages.
    desk = make_desk(team, model=FakeModel(Classification(
        inquiry="Technical", skill="Integrations", priority="P3", language="Klingon", confidence=95,
    )))
    t = await desk.ingest(incoming())
    assert t.language == "English" and t.needs_review
    assert any("language nobody on the team covers" in r for r in t.review_reasons)
    t = await make_desk(team, model=FakeModel(Classification(
        inquiry="Technical", skill="Integrations", priority="P3", language=" spanish ", confidence=95,
    ))).ingest(incoming())
    assert t.language == "Spanish" and not t.needs_review


async def test_no_model_uses_defaults_and_flags_review(team):
    desk = make_desk(team, model=None, crm=None)
    t = await desk.ingest(incoming())
    first = next(iter(team.inquiry_types))
    assert (t.inquiry, t.skill, t.priority, t.language) == (first, team.default_skill(first), "P3", "English")
    assert t.confidence is None and t.needs_review
    assert t.tier == team.default_tier and t.account.source == "none"
    assert t.unsupported and t.draft == []
    assert t.owner


async def test_model_failure_falls_back_to_defaults(team):
    desk = make_desk(team, model=FakeModel(fail=True))
    t = await desk.ingest(incoming())
    assert t.needs_review and t.confidence is None and t.priority == "P3"


async def test_unknown_classification_values_are_replaced_and_flagged(team):
    desk = make_desk(team, model=FakeModel(Classification(
        inquiry="Astrology", skill="Tarot", priority="P9", language="English", confidence=99,
    )))
    t = await desk.ingest(incoming())
    first = next(iter(team.inquiry_types))
    assert t.inquiry == first and t.skill == team.default_skill(first) and t.priority == "P3"
    assert t.needs_review


async def test_unknown_skill_for_known_inquiry_uses_default_skill(team):
    desk = make_desk(team, model=FakeModel(Classification(
        inquiry="Technical", skill="Invoices", priority="P2", language="English", confidence=99,
    )))
    t = await desk.ingest(incoming())
    assert t.skill == team.default_skill("Technical") and t.needs_review


async def test_low_confidence_needs_review(team):
    desk = make_desk(team, model=FakeModel(Classification(
        inquiry="Technical", skill="Integrations", priority="P2", language="English", confidence=50,
    )))
    t = await desk.ingest(incoming())
    assert t.needs_review


async def test_citations_outside_hits_are_dropped(team):
    blocks = [
        DraftBlock(text="Made-up claim.", article_id="A-1", passage=0),  # passage 0 not in hits
        DraftBlock(text="Other article.", article_id="X-9", passage=1),
        DraftBlock(text="Uncited filler.", article_id=None, passage=None),
    ]
    desk = make_desk(team, model=FakeModel(blocks=blocks))
    t = await desk.ingest(incoming())
    assert t.draft == [] and t.unsupported

    mixed = [*blocks, DraftBlock(text="Select Rotate.", article_id="A-1", passage=1)]
    desk = make_desk(team, model=FakeModel(blocks=mixed))
    t = await desk.ingest(incoming("EXT-2"))
    assert [(b.article_id, b.passage) for b in t.draft] == [("A-1", 1)] and not t.unsupported


async def test_no_hits_means_unsupported(team):
    desk = make_desk(team, kb=FakeKB(hits=[]))
    t = await desk.ingest(incoming())
    assert t.unsupported and t.draft == []


async def test_writeback_failure_does_not_block_and_is_retried(team):
    desk = make_desk(team)
    desk.ticketing.fail_updates = True
    t = await desk.ingest(incoming())
    # Reps see a short category; the exception text goes to the log only.
    assert t.owner and t.sync_error.startswith("Ticketing update failed (unexpected error)")
    assert "ticketing unavailable" not in t.sync_error
    assert any(e.type == "sync" and "failed" in e.text for e in t.history)

    desk.ticketing.fail_updates = False
    t = await desk.confirm_routing(t.id, t.owner)  # any later change retries
    assert t.sync_error is None
    assert desk.ticketing.updates and any("succeeded" in e.text for e in t.history if e.type == "sync")


async def test_duplicate_external_id_is_ignored(team):
    desk = make_desk(team)
    assert await desk.ingest(incoming()) is not None
    assert await desk.ingest(incoming()) is None
    assert len(desk.list_tickets()) == 1


async def test_approve_writes_private_note_with_numbered_sources(team):
    desk = make_desk(team)
    t = await desk.ingest(incoming())
    t = await desk.approve(t.id, t.owner)
    assert t.status == "Waiting" and t.draft == []
    reply = t.approved[0]
    assert reply.note_ref == "note-1" and reply.note_error is None
    ext, text = desk.ticketing.notes[0]
    assert ext == "EXT-1"
    assert "Select Rotate to issue a new key. [1]" in text
    assert "Sources" in text
    assert "[1] Reset an API key (A-1, passage 2)" in text
    assert f'"{ARTICLE.passages[1].text}"' in text
    assert "Not sent to the customer" in text
    assert reply.sources[0]["quote"] == ARTICLE.passages[1].text


async def test_note_failure_is_kept_and_retryable(team):
    desk = make_desk(team)
    t = await desk.ingest(incoming())
    desk.ticketing.fail_notes = True
    t = await desk.approve(t.id, t.owner)
    assert t.status == "Waiting"
    assert t.approved[0].note_ref is None and t.approved[0].note_error.startswith("Not saved (unexpected error)")
    assert desk.view(t)["note_pending"] is True

    desk.ticketing.fail_notes = False
    t = await desk.retry_note(t.id, t.owner)
    assert t.approved[0].note_ref == "note-1" and t.approved[0].note_error is None
    with pytest.raises(WorkflowError, match="no internal note"):
        await desk.retry_note(t.id, t.owner)


async def test_regenerate_is_explicit_and_owner_only(team):
    desk = make_desk(team)
    t = await desk.ingest(incoming())
    t = await desk.save_draft(t.id, [(0, "Human wording.")], None, None, t.owner)
    assert t.draft[0].needs_recheck
    other = next(s.id for s in team.staff if s.id != t.owner)
    with pytest.raises(WorkflowError, match="assigned representative"):
        await desk.regenerate(t.id, other)
    # nothing else replaces the human edit
    t = await desk.confirm_priority(t.id, t.owner)
    assert t.draft[0].text == "Human wording."
    t = await desk.regenerate(t.id, t.owner)
    assert t.draft[0].text == "Select Rotate to issue a new key." and not t.draft[0].needs_recheck
    assert t.history[-1].type == "regenerated"


async def test_edited_claim_blocks_approval_until_checked(team):
    desk = make_desk(team)
    t = await desk.ingest(incoming())
    t = await desk.save_draft(t.id, [(0, "Rotating never breaks anything.")], None, None, t.owner)
    with pytest.raises(WorkflowError, match="Recheck"):
        await desk.approve(t.id, t.owner)
    t = await desk.recheck(t.id, 0, t.owner)
    assert t.draft[0].recheck_note.startswith("May not be supported")
    assert t.draft[0].needs_recheck  # advisory only
    t = await desk.mark_checked(t.id, 0, t.owner)
    t = await desk.approve(t.id, t.owner)
    assert t.status == "Waiting"


async def test_actor_required(team):
    desk = make_desk(team)
    t = await desk.ingest(incoming())
    with pytest.raises(ActorRequired):
        await desk.approve(t.id, None)
    with pytest.raises(ActorRequired):
        await desk.approve(t.id, "nobody")


async def test_handoff_accept_writes_back_new_owner(team):
    map_ticketing_accounts(team)
    desk = make_desk(team)
    t = await desk.ingest(incoming(), )
    fields = RoutingFields(inquiry="Technical", skill="Reporting", language="English", tier="Gold")
    t = await desk.request_handoff(t.id, fields, True, "Needs reporting", t.owner)
    assert t.pending and t.owner != t.pending.to_id
    to = t.pending.to_id
    before = len(desk.ticketing.updates)
    t = await desk.accept_handoff(t.id, to)
    assert t.owner == to and t.skill == "Reporting"
    assert len(desk.ticketing.updates) == before + 1
    assert desk.ticketing.updates[-1] == {"id": "EXT-1", "owner": f"acc-{to}", "inquiry": None, "priority": None}


async def test_set_priority_writes_back_and_deadline_is_derived(team):
    desk = make_desk(team)
    t = await desk.ingest(incoming())
    assert desk.view(t)["deadline_minutes"] == team.sla_targets["Gold"]["P2"]
    t = await desk.set_priority(t.id, "P1", t.owner)
    assert desk.ticketing.updates[-1]["priority"] == "P1"
    assert desk.view(t)["deadline_minutes"] == team.sla_targets["Gold"]["P1"]


async def test_kb_search_hits_drive_citations(team):
    hit = SearchHit(article=ARTICLE, passage=0, score=1)
    desk = make_desk(team, kb=FakeKB(hits=[hit]))
    t = await desk.ingest(incoming())  # the model cites passage 1, which is not a hit
    assert t.unsupported
