"""Builds the Desk from settings.

This is the only module in support_desk that imports `demo`, and only when
demo mode is on.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from support_desk.clock import FrozenClock, SystemClock
from support_desk.config import Settings
from support_desk.service import Desk
from support_desk.store import Store
from support_desk.team import load_team


@dataclass
class Wiring:
    desk: Desk
    demo: Any = None  # the demo.connectors module in demo mode, else None


def build(settings: Settings, store: Store | None = None) -> Wiring:
    store = store or Store(settings.database_url)
    store.create_all()
    if settings.demo:
        return _build_demo(settings, store)

    from support_desk.ai.providers import build_model
    from support_desk.connectors.factory import (
        build_crm,
        build_knowledge_base,
        build_ticketing,
    )

    assert settings.team_file is not None  # enforced by load_settings
    team = load_team(settings.team_file)
    env = settings.env
    desk = Desk(
        team=team,
        store=store,
        clock=SystemClock(),
        ticketing=build_ticketing(env),
        crm=build_crm(env),
        kb=build_knowledge_base(env),
        model=build_model(env),
        demo=False,
    )
    return Wiring(desk=desk)


def _build_demo(settings: Settings, store: Store) -> Wiring:
    import demo.connectors as sim
    from demo.seed import DATA

    team = load_team(DATA / "team.yaml")  # the demo tickets need the demo team
    clock = FrozenClock.from_snapshot(DATA / "snapshot.json")
    desk = Desk(
        team=team,
        store=store,
        clock=clock,
        ticketing=sim.SimulatedTicketing(store, clock),
        crm=sim.SimulatedCRM(),
        kb=sim.SimulatedKnowledgeBase(),
        model=sim.SimulatedModel(team),
        demo=True,
    )
    with store.transaction() as tx:
        empty = tx.count() == 0
    if empty:
        sim.seed(store, team, clock.now())
    return Wiring(desk=desk, demo=sim)
