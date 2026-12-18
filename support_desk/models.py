"""Pydantic models shared across the application (spec section 4)."""

from __future__ import annotations

from datetime import date, datetime
from typing import Literal

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, model_validator


class RoutingFields(BaseModel):
    """The four values that decide who gets a ticket."""

    inquiry: str
    skill: str
    language: str
    tier: str


class Message(BaseModel):
    sender: Literal["customer", "rep"]
    text: str
    time: datetime


class DraftBlock(BaseModel):
    """One claim in the reply, with its citation."""

    text: str
    article_id: str | None = None  # None = written by the rep, no citation
    passage: int | None = None  # index into Article.passages
    needs_recheck: bool = False
    recheck_note: str | None = None  # advisory model verdict, if a model is configured


class Handoff(BaseModel):
    from_id: str
    to_id: str
    fields: RoutingFields
    specialist: bool
    note: str
    time: datetime
    why: list[str]
    fallback: bool


class HistoryEvent(BaseModel):
    # assigned, requested, accepted, cancelled, routing, priority, approved,
    # resolved, reopened, regenerated
    type: str
    actor: str  # staff id, or "system"
    time: datetime
    text: str
    before: str = ""
    after: str = ""
    to_id: str | None = None
    from_id: str | None = None


class ApprovedReply(BaseModel):
    body: str
    actor: str
    time: datetime
    sources: list[dict]  # {article_id, passage, title, quote, approved_text}
    note_ref: str | None = None  # id of the private note in the ticketing system
    note_error: str | None = None  # last failure writing the note; retryable


class Account(BaseModel):
    """Trusted account information from the CRM."""

    id: str | None = None
    company: str | None = None
    tier: str | None = None
    seats: int | None = None
    csm: str | None = None
    source: str = "crm"


class Ticket(BaseModel):
    id: str
    external_id: str
    subject: str
    preview: str
    customer_name: str
    customer_email: str
    channel: str = "Email"
    account: Account = Field(default_factory=Account)
    inquiry: str
    skill: str
    language: str
    tier: str
    priority: str
    status: Literal["Open", "Waiting", "Resolved"] = "Open"
    owner: str  # staff id; never empty
    assigned_why: list[str] = Field(default_factory=list)
    confidence: int | None = None  # 0-100 for the AI suggestion
    needs_review: bool = False
    unsupported: bool = False  # no knowledge base passage supports an answer
    routing_confirmed: bool = False
    priority_confirmed: bool = False
    created_at: datetime
    sla_breached: bool = False
    messages: list[Message] = Field(default_factory=list)
    draft: list[DraftBlock] = Field(default_factory=list)
    closing: str = ""
    closing_edited: bool = False
    manual: str = ""  # manually written reply when there is no draft
    pending: Handoff | None = None
    reassigned_by: str | None = None
    history: list[HistoryEvent] = Field(default_factory=list)
    approved: list[ApprovedReply] = Field(default_factory=list)
    sync_error: str | None = None  # last failed write-back to the ticketing system

    @property
    def fields(self) -> RoutingFields:
        return RoutingFields(
            inquiry=self.inquiry, skill=self.skill, language=self.language, tier=self.tier
        )


class Passage(BaseModel):
    heading: str
    text: str


class Article(BaseModel):
    id: str
    title: str
    section: str = ""
    updated: str = ""
    url: str | None = None
    passages: list[Passage]


class SearchHit(BaseModel):
    article: Article
    passage: int
    score: float


class Staff(BaseModel):
    """A person who can own tickets (spec section 3)."""

    model_config = ConfigDict(extra="forbid")

    id: str
    name: str
    role: str = ""
    languages: list[str] = Field(default_factory=list)
    inquiries: list[str] = Field(default_factory=list)
    skills: list[str] = Field(default_factory=list)
    qualifications: list[str] = Field(default_factory=list)
    specialist: bool = False
    on_call: bool = False
    shift: str | None = None  # "HH:MM-HH:MM" in the team timezone; None = always on shift
    available: bool = True  # False removes the person from routing
    external_ids: dict[str, str] = Field(default_factory=dict)
    initials: str = ""  # display only
    color: str = ""  # display only

    @property
    def first_name(self) -> str:
        return self.name.split(" ")[0] if self.name else self.id


class EscalationRule(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tier: str
    priority: str
    require: Literal["on_call"] = "on_call"


class TeamConfig(BaseModel):
    """The whole team and routing file."""

    model_config = ConfigDict(extra="forbid")

    timezone: str = "UTC"
    inquiry_types: dict[str, list[str]]
    restricted: dict[str, str] = Field(default_factory=dict)
    restricted_reasons: dict[str, str] = Field(default_factory=dict)  # qualification -> reason
    escalation: list[EscalationRule] = Field(default_factory=list)
    fallback_supervisors: list[str]
    tiers: list[str]
    default_tier: str
    priorities: list[str]
    sla_targets: dict[str, dict[str, int]]
    review_below_confidence: int = 80
    business_hours: dict[str, list[str]] | None = None  # weekday key -> "HH:MM-HH:MM" ranges, team timezone
    holidays: list[date] = Field(default_factory=list)  # closed dates (only used with business_hours)
    priority_guidance: dict[str, str] = Field(default_factory=dict)  # priority -> when it applies
    staff: list[Staff]
    _sla_calendar: Any = PrivateAttr(default=None)  # parsed business_hours, filled on first use

    @model_validator(mode="after")
    def _check(self) -> "TeamConfig":
        from zoneinfo import ZoneInfo

        try:
            ZoneInfo(self.timezone)
        except Exception as exc:  # unknown zone name
            raise ValueError(f"Unknown timezone: {self.timezone}") from exc
        from support_desk.rules.sla import parse_calendar

        parse_calendar(self.business_hours, self.holidays)  # raises ValueError when malformed
        for pr in self.priority_guidance:
            if pr not in self.priorities:
                raise ValueError(f"priority_guidance names an unknown priority: {pr}")
        ids = [s.id for s in self.staff]
        if len(set(ids)) != len(ids):
            raise ValueError("Staff ids must be unique.")
        if not self.inquiry_types:
            raise ValueError("inquiry_types must not be empty.")
        for inquiry in self.restricted:
            if inquiry not in self.inquiry_types:
                raise ValueError(f"restricted names an unknown inquiry type: {inquiry}")
        for rule in self.escalation:
            if rule.tier not in self.tiers or rule.priority not in self.priorities:
                raise ValueError("escalation names an unknown tier or priority.")
        if not self.fallback_supervisors:
            raise ValueError("fallback_supervisors must not be empty.")
        for sid in self.fallback_supervisors:
            if sid not in ids:
                raise ValueError(f"fallback supervisor is not in staff: {sid}")
        if self.default_tier not in self.tiers:
            raise ValueError("default_tier must be one of tiers.")
        for tier in self.tiers:
            targets = self.sla_targets.get(tier)
            if targets is None or any(p not in targets for p in self.priorities):
                raise ValueError(f"sla_targets must cover every priority for tier {tier}.")
        for s in self.staff:
            for inquiry in s.inquiries:
                if inquiry not in self.inquiry_types:
                    raise ValueError(f"{s.id} lists an unknown inquiry type: {inquiry}")
        return self

    def get_staff(self, staff_id: str) -> Staff:
        for s in self.staff:
            if s.id == staff_id:
                return s
        raise KeyError(staff_id)

    def default_skill(self, inquiry: str) -> str:
        return self.inquiry_types[inquiry][0]


class RouteResult(BaseModel):
    person: Staff
    why: list[str]
    fallback: bool = False


class Classification(BaseModel):
    inquiry: str
    skill: str
    priority: str
    language: str
    confidence: int
    reason: str = ""


class DraftResult(BaseModel):
    blocks: list[DraftBlock]
    closing: str = ""
    unsupported: bool = False


class RecheckVerdict(BaseModel):
    supported: bool
    note: str


class IncomingTicket(BaseModel):
    external_id: str
    subject: str
    body: str
    customer_name: str
    customer_email: str
    channel: str = "Email"
    language: str | None = None
    created_at: datetime | None = None
