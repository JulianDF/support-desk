"""JSON API (spec section 9). Every route needs the session."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from support_desk import clock as clock_mod
from support_desk.models import IncomingTicket, RoutingFields
from support_desk.rules.routing import load_counts
from support_desk.service import Desk
from support_desk.team import is_available
from support_desk.web.auth import ApiError, require_session, same_origin


class MeBody(BaseModel):
    staff_id: str


class RouteBody(BaseModel):
    fields: RoutingFields
    specialist: bool = False


class HandoffBody(RouteBody):
    note: str = Field("", max_length=2000)


class PriorityBody(BaseModel):
    priority: str


class BlockEdit(BaseModel):
    index: int
    text: str = Field(max_length=5000)


class DraftBody(BaseModel):
    blocks: list[BlockEdit] = []
    closing: str | None = Field(None, max_length=2000)
    manual: str | None = Field(None, max_length=20000)


class SimulateBody(BaseModel):
    subject: str | None = Field(None, max_length=300)
    body: str | None = Field(None, max_length=10000)
    customer_name: str | None = Field(None, max_length=120)
    email: str | None = Field(None, max_length=200)
    channel: str | None = Field(None, max_length=40)


def desk_of(request: Request) -> Desk:
    return request.app.state.desk


def default_actor(desk: Desk) -> str | None:
    """The first person in the team file who owns tickets."""
    owners = {t.owner for t in desk.list_tickets()}
    return next((s.id for s in desk.team.staff if s.id in owners), None)


def actor_of(request: Request) -> str | None:
    staff_id = request.session.get("staff_id")
    desk = desk_of(request)
    if staff_id and any(s.id == staff_id for s in desk.team.staff):
        return staff_id
    if desk.demo:
        staff_id = default_actor(desk)
        if staff_id:
            request.session["staff_id"] = staff_id
        return staff_id
    return None


def team_view(desk: Desk, tickets, now) -> dict:
    team = desk.team
    load = load_counts(tickets)
    staff = []
    for s in team.staff:
        initials = s.initials or "".join(w[0] for w in s.name.split()[:2]).upper()
        staff.append(
            {
                "id": s.id,
                "name": s.name,
                "first_name": s.first_name,
                "initials": initials,
                "color": s.color or "slate",
                "role": s.role,
                "shift": s.shift,
                "languages": s.languages,
                "inquiries": s.inquiries,
                "skills": s.skills,
                "qualifications": s.qualifications,
                "specialist": s.specialist,
                "on_call": s.on_call,
                "available": is_available(team, s, now),
                "load": load.get(s.id, 0),
            }
        )
    return {
        "timezone": team.timezone,
        "staff": staff,
        "inquiry_types": team.inquiry_types,
        "restricted": team.restricted,
        "priorities": team.priorities,
        "tiers": team.tiers,
        "default_tier": team.default_tier,
        "sla_targets": team.sla_targets,
        "review_below_confidence": team.review_below_confidence,
        "fallback_supervisors": team.fallback_supervisors,
    }


def router() -> APIRouter:
    r = APIRouter(prefix="/api", dependencies=[Depends(require_session)])
    mutate = [Depends(same_origin)]

    @r.get("/state")
    def state(request: Request):
        desk = desk_of(request)
        now = desk.now()
        tickets = desk.list_tickets()
        me = actor_of(request)
        out = {
            "mode": "demo" if desk.demo else "live",
            "now": now.isoformat(),
            "now_label": clock_mod.label(now, desk.team.timezone, desk.clock.frozen),
            "me": {"user": request.session.get("user"), "staff_id": me},
            "team": team_view(desk, tickets, now),
            "tickets": [desk.view(t, now) for t in tickets],
            "brand": request.app.state.brand.public(),
            "capabilities": desk.capabilities(),
        }
        if desk.demo:
            by_external = {t.external_id: t.id for t in tickets}
            log: dict[str, list] = {}
            with desk.store.transaction() as tx:
                for entry in tx.log_entries():
                    tid = by_external.get(entry["external_id"], entry["external_id"])
                    log.setdefault(tid, []).append(entry)
            out["demo"] = {"ticketing_log": log}
        return out

    @r.post("/me", dependencies=mutate)
    def choose_me(request: Request, body: MeBody):
        desk = desk_of(request)
        if not any(s.id == body.staff_id for s in desk.team.staff):
            raise ApiError(404, "Unknown staff member.")
        request.session["staff_id"] = body.staff_id
        return {"staff_id": body.staff_id}

    @r.get("/articles/{article_id}")
    async def article(request: Request, article_id: str):
        a = await desk_of(request).get_article(article_id)
        if a is None:
            raise ApiError(404, "Article not found.")
        return a.model_dump(mode="json")

    @r.post("/tickets/{tid}/route-preview", dependencies=mutate)
    def route_preview(request: Request, tid: str, body: RouteBody):
        result = desk_of(request).route_preview(tid, body.fields, body.specialist)
        return {
            "person": {"id": result.person.id, "name": result.person.name, "role": result.person.role},
            "why": result.why,
            "fallback": result.fallback,
        }

    def done(request: Request, ticket) -> dict:
        return desk_of(request).view(ticket)

    @r.post("/tickets/{tid}/handoff", dependencies=mutate)
    async def handoff(request: Request, tid: str, body: HandoffBody):
        t = await desk_of(request).request_handoff(
            tid, body.fields, body.specialist, body.note, actor_of(request)
        )
        return done(request, t)

    simple = {
        "handoff/accept": "accept_handoff",
        "handoff/cancel": "cancel_handoff",
        "confirm-routing": "confirm_routing",
        "confirm-priority": "confirm_priority",
        "regenerate": "regenerate",
        "approve": "approve",
        "retry-note": "retry_note",
        "resolve": "resolve",
        "reopen": "reopen",
    }
    for path, method in simple.items():

        def make(method: str):
            async def endpoint(request: Request, tid: str):
                fn = getattr(desk_of(request), method)
                return done(request, await fn(tid, actor_of(request)))

            endpoint.__name__ = method
            return endpoint

        r.add_api_route(f"/tickets/{{tid}}/{path}", make(method), methods=["POST"], dependencies=mutate)

    @r.post("/tickets/{tid}/priority", dependencies=mutate)
    async def priority(request: Request, tid: str, body: PriorityBody):
        t = await desk_of(request).set_priority(tid, body.priority, actor_of(request))
        return done(request, t)

    @r.post("/tickets/{tid}/draft", dependencies=mutate)
    async def draft(request: Request, tid: str, body: DraftBody):
        t = await desk_of(request).save_draft(
            tid, [(b.index, b.text) for b in body.blocks], body.closing, body.manual, actor_of(request)
        )
        return done(request, t)

    @r.post("/tickets/{tid}/draft/{index}/recheck", dependencies=mutate)
    async def recheck(request: Request, tid: str, index: int):
        t = await desk_of(request).recheck(tid, index, actor_of(request))
        return done(request, t)

    @r.post("/tickets/{tid}/draft/{index}/checked", dependencies=mutate)
    async def checked(request: Request, tid: str, index: int):
        t = await desk_of(request).mark_checked(tid, index, actor_of(request))
        return done(request, t)

    # ---- demo only

    def demo_module(request: Request):
        sim = request.app.state.demo
        if sim is None:
            raise ApiError(404, "Only available in demo mode.")
        return sim

    @r.post("/demo/reset", dependencies=mutate)
    def demo_reset(request: Request):
        sim = demo_module(request)
        desk = desk_of(request)
        n = sim.seed(desk.store, desk.team, desk.now())
        request.session.pop("staff_id", None)
        return {"seeded": n, "staff_id": actor_of(request)}

    @r.post("/demo/simulate-ticket", dependencies=mutate)
    async def demo_simulate(request: Request, body: SimulateBody | None = None):
        sim = demo_module(request)
        desk = desk_of(request)
        body = body or SimulateBody()
        if body.subject or body.body:
            sample = {
                "subject": body.subject or "New request",
                "body": body.body or body.subject or "",
                "customer_name": body.customer_name or "Demo Customer",
                "customer_email": body.email or "customer@demo.example",
                "channel": body.channel or "Email",
            }
        else:
            sample = sim.next_sample(desk.store)
        incoming = IncomingTicket(external_id=sim.next_external_id(desk.store), **sample)
        t = await desk.ingest(incoming)
        if t is None:
            raise ApiError(409, "That ticket already exists.")
        return done(request, t)

    return r
