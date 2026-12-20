"""JSON API (spec section 9). Every route needs the session.

Who acts on a ticket: a rep account always acts as its linked staff member.
The admin has no staff identity; in demo mode the admin chooses who to work as
("Working as") so both sides of a handoff can be shown, and in live mode the
admin cannot change tickets.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from support_desk import clock as clock_mod
from support_desk.models import IncomingTicket, RoutingFields
from support_desk.rules.routing import load_counts, waiting_counts
from support_desk.service import RESOLVED_LIMIT, Desk, InvalidField
from support_desk.team import is_available
from support_desk.web.auth import (
    ApiError,
    Identity,
    identity,
    require_admin,
    require_session,
    same_origin,
)

ADMIN_CANNOT_ACT = "Log in with a rep account to work on tickets."


class MeBody(BaseModel):
    staff_id: str


class NewUserBody(BaseModel):
    username: str = Field(max_length=64)
    password: str = Field(max_length=256)
    staff_id: str | None = Field(None, max_length=64)
    role: str = "rep"


class PasswordBody(BaseModel):
    password: str = Field(max_length=256)


class ActiveBody(BaseModel):
    active: bool


class OwnPasswordBody(BaseModel):
    current_password: str = Field(max_length=256)
    new_password: str = Field(max_length=256)


class RouteBody(BaseModel):
    fields: RoutingFields
    specialist: bool = False


class HandoffBody(RouteBody):
    note: str = Field("", max_length=2000)


class ReassignPreviewBody(BaseModel):
    fields: RoutingFields | None = None  # None: keep the ticket's routing fields
    to_id: str | None = Field(None, max_length=64)  # None: the routing rules choose


class ReassignBody(ReassignPreviewBody):
    reason: str = Field(max_length=2000)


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
    owners = desk.owner_ids()
    return next((s.id for s in desk.team.staff if s.id in owners), None)


def can_switch_staff(request: Request, who: Identity) -> bool:
    return who.is_admin and desk_of(request).demo


def current_staff(request: Request) -> str | None:
    """The staff id the logged-in user works as, or None."""
    who = identity(request)
    if who is None:
        return None
    desk = desk_of(request)
    if not who.is_admin:
        return who.staff_id
    if not desk.demo:
        return None
    staff_id = request.session.get("staff_id")
    if staff_id and any(s.id == staff_id for s in desk.team.staff):
        return staff_id
    staff_id = default_actor(desk)
    if staff_id:
        request.session["staff_id"] = staff_id
    return staff_id


def actor_of(request: Request) -> str | None:
    """The actor for a ticket change. The live-mode admin may not change tickets."""
    staff_id = current_staff(request)
    if staff_id is None and not desk_of(request).demo:
        raise ApiError(409, ADMIN_CANNOT_ACT)
    return staff_id


def team_view(desk: Desk, tickets, now) -> dict:
    team = desk.team
    load = load_counts(tickets)
    waiting = waiting_counts(tickets)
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
                "load": load.get(s.id, 0),  # Open tickets and incoming handoffs
                "waiting": waiting.get(s.id, 0),  # replied, waiting for the customer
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
        "fallback_supervisors": team.fallback_supervisors,  # the supervisors
        "languages": team.languages,
    }


def router() -> APIRouter:
    r = APIRouter(prefix="/api", dependencies=[Depends(require_session)])
    mutate = [Depends(same_origin)]

    @r.get("/state")
    def state(request: Request):
        desk = desk_of(request)
        now = desk.now()
        tickets, resolved_total = desk.queue(RESOLVED_LIMIT)
        who: Identity = identity(request)
        me = {
            "user": who.user,
            "role": who.role,
            "staff_id": current_staff(request),
            "can_switch_staff": can_switch_staff(request, who),
            "must_change_password": who.must_change_password,
        }
        if who.must_change_password:
            # Nothing else until the password is changed.
            return {
                "mode": "demo" if desk.demo else "live",
                "me": me,
                "brand": request.app.state.brand.public(),
            }
        out = {
            "mode": "demo" if desk.demo else "live",
            "now": now.isoformat(),
            "now_label": clock_mod.label(now, desk.team.timezone, desk.clock.frozen),
            "me": me,
            "team": team_view(desk, tickets, now),
            "tickets": desk.views(tickets, now),
            # Every unresolved ticket is listed; resolved ones only the most recent RESOLVED_LIMIT.
            "resolved_total": resolved_total,
            "brand": request.app.state.brand.public(),
            "capabilities": desk.capabilities(),
        }
        if who.is_admin:
            # Incoming ticket events not processed yet, and the ones that failed (with their error).
            out["intake"] = request.app.state.intake.status()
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
        who: Identity = identity(request)
        if not who.is_admin:
            raise ApiError(403, "A rep account always works as its own staff member.")
        if not desk.demo:
            raise ApiError(409, ADMIN_CANNOT_ACT)
        if not any(s.id == body.staff_id for s in desk.team.staff):
            raise ApiError(404, "Unknown staff member.")
        request.session["staff_id"] = body.staff_id
        return {"staff_id": body.staff_id}

    # ---- accounts

    def accounts(request: Request):
        return request.app.state.accounts

    admin = [Depends(require_admin)]
    admin_mutate = [Depends(require_admin), Depends(same_origin)]

    @r.get("/health", dependencies=admin)
    def health(request: Request):
        counts = request.app.state.intake.status(failed_limit=0)
        return {
            "status": "ok",
            "mode": request.app.state.settings.mode,
            "intake": {"pending": counts["pending"], "failed": counts["failed"]},
        }

    @r.get("/users", dependencies=admin)
    def list_users(request: Request):
        return {"users": accounts(request).list_all(), "admin_user": request.app.state.settings.admin_user}

    @r.post("/users", dependencies=admin_mutate, status_code=201)
    def create_user(request: Request, body: NewUserBody):
        return accounts(request).create(body.username, body.password, body.staff_id, body.role)

    @r.post("/users/{user_id}/password", dependencies=admin_mutate)
    def reset_password(request: Request, user_id: int, body: PasswordBody):
        return accounts(request).reset_password(user_id, body.password)

    @r.post("/users/{user_id}/active", dependencies=admin_mutate)
    def set_active(request: Request, user_id: int, body: ActiveBody):
        return accounts(request).set_active(user_id, body.active)

    @r.delete("/users/{user_id}", dependencies=admin_mutate)
    def delete_user(request: Request, user_id: int):
        accounts(request).delete(user_id)
        return {"deleted": user_id}

    @r.post("/account/password", dependencies=mutate)
    def change_own_password(request: Request, body: OwnPasswordBody):
        who: Identity = identity(request)
        if who.account_id is None:
            raise ApiError(409, "The admin password is set in the environment, not here.")
        request.session["fp"] = accounts(request).change_own_password(
            who.account_id, body.current_password, body.new_password
        )
        return {"changed": True}

    @r.get("/articles/{article_id}")
    async def article(request: Request, article_id: str):
        a = await desk_of(request).get_article(article_id)
        if a is None:
            raise ApiError(404, "Article not found.")
        return a.model_dump(mode="json")

    def preview(result) -> dict:
        return {
            "person": {"id": result.person.id, "name": result.person.name, "role": result.person.role},
            "why": result.why,
            "fallback": result.fallback,
        }

    def invalid(exc: InvalidField) -> ApiError:
        return ApiError(422, str(exc))

    @r.post("/tickets/{tid}/route-preview", dependencies=mutate)
    def route_preview(request: Request, tid: str, body: RouteBody):
        try:
            return preview(desk_of(request).route_preview(tid, body.fields, body.specialist))
        except InvalidField as exc:
            raise invalid(exc) from exc

    def done(request: Request, ticket) -> dict:
        return desk_of(request).view(ticket)

    @r.post("/tickets/{tid}/handoff", dependencies=mutate)
    async def handoff(request: Request, tid: str, body: HandoffBody):
        try:
            t = await desk_of(request).request_handoff(
                tid, body.fields, body.specialist, body.note, actor_of(request)
            )
        except InvalidField as exc:
            raise invalid(exc) from exc
        return done(request, t)

    # Supervisors (fallback_supervisors in the team file) move a ticket at once, with a reason.
    @r.post("/tickets/{tid}/reassign-preview", dependencies=mutate)
    def reassign_preview(request: Request, tid: str, body: ReassignPreviewBody):
        try:
            return preview(desk_of(request).reassign_preview(tid, body.fields, body.to_id, actor_of(request)))
        except InvalidField as exc:
            raise invalid(exc) from exc

    @r.post("/tickets/{tid}/reassign", dependencies=mutate)
    async def reassign(request: Request, tid: str, body: ReassignBody):
        try:
            t = await desk_of(request).reassign(tid, body.fields, body.to_id, body.reason, actor_of(request))
        except InvalidField as exc:
            raise invalid(exc) from exc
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

    @r.post("/tickets/{tid}/draft/{index}/delete", dependencies=mutate)
    async def delete_block(request: Request, tid: str, index: int):
        t = await desk_of(request).delete_block(tid, index, actor_of(request))
        return done(request, t)

    @r.post("/tickets/{tid}/closing/checked", dependencies=mutate)
    async def closing_checked(request: Request, tid: str):
        t = await desk_of(request).confirm_closing(tid, actor_of(request))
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
        return {"seeded": n, "staff_id": current_staff(request)}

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
