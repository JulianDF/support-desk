"""Builds the Desk from settings.

This is the only module in support_desk that imports `demo`, and only when
demo mode is on.

The database remembers the mode that first initialised it. Live mode refuses a
database demo mode has used (demo tickets, and accounts made with the public
demo login, must never reach live mode), and demo mode refuses a live database
(a demo reset deletes every ticket).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from support_desk.clock import FrozenClock, SystemClock
from support_desk.config import ConfigError, Settings
from support_desk.service import Desk
from support_desk.store import Store, Tx
from support_desk.team import load_team


@dataclass
class Wiring:
    desk: Desk
    demo: Any = None  # the demo.connectors module in demo mode, else None


MODE_KEY = "mode"
DEMO_TRACE = "demo.sample_index"  # a setting only demo mode writes (on every seed)


def _infer_mode(tx: Tx) -> str | None:
    """The mode that used a database created before the mode marker existed; None if unused."""
    if tx.has_setting(DEMO_TRACE):
        return "demo"
    if tx.count() or tx.user_count():
        return "live"
    return None


def check_mode(store: Store, mode: str) -> None:
    """Record the mode on a new database; refuse a database the other mode set up."""
    with store.transaction() as tx:
        recorded = tx.get_meta(MODE_KEY)
        if recorded is None:
            recorded = _infer_mode(tx) or mode
            tx.set_meta(MODE_KEY, recorded)
    if recorded == mode:
        return
    if mode == "live":
        raise ConfigError(
            "Refusing to start in live mode: this database was set up by demo mode and may hold "
            "demo tickets and accounts created with the public demo login. Point DATABASE_URL at "
            "a new, empty database. With Docker Compose, `docker compose down -v` deletes the "
            "database volume and everything in it."
        )
    raise ConfigError(
        f"Refusing to start in demo mode: this database was set up by {recorded} mode, and the "
        "demo replaces every ticket when it is reset. Run the demo against a separate database: "
        "with Docker Compose run it from a second copy of this folder that has no .env file, "
        "otherwise use a different DATABASE_URL or SUPPORT_DESK_DATA_DIR."
    )


def build(settings: Settings, store: Store | None = None) -> Wiring:
    store = store or Store(settings.database_url)
    store.create_all()
    check_mode(store, settings.mode)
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
