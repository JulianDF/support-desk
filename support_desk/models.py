"""Pydantic models shared across the application (spec section 4)."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Literal
from uuid import uuid4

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
    """One claim in the reply, with its citation.

    The cited passage is copied into the block when the draft is made (`snapshot`),
    so what the rep reviews, confirms and approves cannot drift when the article
    is edited later. Blocks saved before snapshots existed load with the
    snapshot fields empty; approval then reads the current text and asks the
    rep to confirm it.
    """

    text: str
    article_id: str | None = None  # None = written by the rep, no citation
    passage: int | None = None  # index into Article.passages
    needs_recheck: bool = False
    recheck_note: str | None = None  # advisory model verdict, if a model is configured
    check_note: str | None = None  # why the rep must confirm this paragraph (support check, source change)
    # Copy of the cited source, taken at drafting (or when the rep confirmed a changed source).
    snapshot: str | None = None
    source_title: str | None = None
    source_heading: str | None = None
    source_url: str | None = None
    # ok = matches the knowledge base; changed = differed at approval and was replaced by the
    # current text; missing = no longer in the knowledge base; unverified = could not be re-read
    source_status: str = "ok"
    previous_snapshot: str | None = None  # the text before a detected change, shown to the rep
    quotes: list[str] = Field(default_factory=list)  # verbatim supporting sentence(s) inside the snapshot
    original_text: str | None = None  # the AI's wording when the draft was made
    confirmed_by: str | None = None  # staff id of the rep who confirmed the claim against its source
    confirmed_at: datetime | None = None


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
    # assigned, requested, accepted, cancelled, reassigned (by a supervisor), tier,
    # routing, priority, approved, resolved, reopened, regenerated, edited (claim,
    # sign-off or manual reply; consecutive saves are merged), deleted, checked,
    # rechecked; system: sync, note, draft, intake, source
    type: str
    actor: str  # staff id, or "system"
    time: datetime
    text: str
    before: str = ""
    after: str = ""
    to_id: str | None = None
    from_id: str | None = None


def _approval_id() -> str:
    return uuid4().hex[:12]


class ApprovedReply(BaseModel):
    # Unique per approval; written into the internal note so a retry can find a note that
    # was created although the answer was lost.
    id: str = Field(default_factory=_approval_id)
    body: str
    actor: str
    time: datetime
    # {article_id, passage, title, url, heading, quote (the source text the rep saw), supporting
    #  (verbatim sentences), status, approved_text, original_text, confirmed_by}
    sources: list[dict]
    closing_confirmed_by: str | None = None  # a flagged sign-off was confirmed by this rep
    note_ref: str | None = None  # id of the private note in the ticketing system
    note_error: str | None = None  # last failure writing the note; retryable
    note_attempts: int = 0  # note writes started
    note_writing_since: datetime | None = None  # a write is in flight (a lease; see service.NOTE_LEASE)


class Account(BaseModel):
    """Trusted account information from the CRM."""

    id: str | None = None
    company: str | None = None
    tier: str | None = None
    seats: int | None = None
    csm: str | None = None
    # crm = found in the CRM; none = no account found (or no CRM configured);
    # pending = lookup not finished yet; unavailable = the CRM lookup failed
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
    review_reasons: list[str] = Field(default_factory=list)  # why the classification needs a rep's review
    # Suggested values that are not written to the ticketing system until a rep confirms them
    # (the inquiry when no AI suggestion was available; the priority when the suggestion was flagged).
    hold_inquiry: bool = False
    hold_priority: bool = False
    intake_pending: bool = False  # routed on defaults; the account lookup and AI suggestion are still running
    intake_error: str | None = None  # the automatic intake gave up; the ticket keeps its default routing
    unsupported: bool = False  # no knowledge base passage supports an answer
    routing_confirmed: bool = False
    priority_confirmed: bool = False
    created_at: datetime
    sla_breached: bool = False
    messages: list[Message] = Field(default_factory=list)
    draft: list[DraftBlock] = Field(default_factory=list)
    closing: str = ""
    closing_edited: bool = False
    closing_check: str | None = None  # why the sign-off needs a rep's confirmation (support check)
    closing_confirmed_by: str | None = None
    manual: str = ""  # manually written reply when there is no draft
    pending: Handoff | None = None
    reassigned_by: str | None = None
    history: list[HistoryEvent] = Field(default_factory=list)
    approved: list[ApprovedReply] = Field(default_factory=list)
    sync_error: str | None = None  # last failed write-back to the ticketing system
    # Values last written to the ticketing system successfully ("owner" = the owner's id in that
    # system, "inquiry", "priority"). A write-back sends only fields that differ from these, so a
    # field a person changed in the ticketing system is not overwritten by an unrelated app change.
    synced: dict[str, str] = Field(default_factory=dict)
    # Set at the first approved reply: the first-response SLA clock stops here.
    first_response_at: datetime | None = None
    # The current owner was chosen by the supervisor fallback (nobody eligible was available).
    assigned_fallback: bool = False
    # A supervisor set or accepted the current tier; a tier looser than the CRM's is then not flagged.
    tier_reviewed_by: str | None = None
    _version: int | None = PrivateAttr(default=None)  # store row version at load; None for new

    @model_validator(mode="after")
    def _first_response(self) -> Ticket:
        # Tickets saved before first_response_at existed: the first approval is the first response.
        if self.first_response_at is None and self.approved:
            self.first_response_at = self.approved[0].time
        return self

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
    # public = may be used to draft and cite customer replies; internal = never sent to the
    # drafting model or cited (front matter `audience: internal`)
    audience: Literal["public", "internal"] = "public"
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
    # Weekdays the person works ("mon" ... "sun"). None: the business-hours calendar's open days
    # when the team file has one, otherwise every day.
    days: list[str] | None = None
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
    # Restricted inquiry type -> words or phrases that indicate it. When the ticket text contains one
    # and the AI suggested another type, the ticket is flagged for review. Empty: the check is off.
    restricted_keywords: dict[str, list[str]] = Field(default_factory=dict)
    business_hours: dict[str, list[str]] | None = None  # weekday key -> "HH:MM-HH:MM" ranges, team timezone
    holidays: list[date] = Field(default_factory=list)  # closed dates (only used with business_hours)
    priority_guidance: dict[str, str] = Field(default_factory=dict)  # priority -> when it applies
    # Words or stems that mark a commitment (refund, guarantee, ...). A drafted claim or sign-off that
    # uses one its cited passage does not is flagged for the rep. None: the built-in list
    # (support_desk.rules.support_check.DEFAULT_COMMITMENT_WORDS); empty: the word rule is off.
    commitment_words: list[str] | None = None
    staff: list[Staff]
    _sla_calendar: Any = PrivateAttr(default=None)  # parsed business_hours, filled on first use

    @model_validator(mode="after")
    def _check(self) -> TeamConfig:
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
        for inquiry, words in self.restricted_keywords.items():
            if inquiry not in self.restricted:
                raise ValueError(f"restricted_keywords names an inquiry type that is not restricted: {inquiry}")
            if any(not isinstance(w, str) or not w.strip() for w in words):
                raise ValueError(f"restricted_keywords for {inquiry} must be non-empty words or phrases.")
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
        from support_desk.team import parse_shift

        for s in self.staff:
            for inquiry in s.inquiries:
                if inquiry not in self.inquiry_types:
                    raise ValueError(f"{s.id} lists an unknown inquiry type: {inquiry}")
            if s.shift:
                try:
                    parse_shift(s.shift)
                except ValueError as exc:
                    raise ValueError(f"Staff member {s.id}: {exc}") from exc
            if s.days is not None:
                from support_desk.rules.sla import DAYS

                bad = [d for d in s.days if str(d).lower() not in DAYS]
                if bad or not s.days:
                    raise ValueError(
                        f"Staff member {s.id}: days must list weekdays as {', '.join(DAYS)}"
                        + (f" (got {bad[0]!r})" if bad else "")
                    )
                s.days = [str(d).lower() for d in s.days]
        return self

    @property
    def languages(self) -> list[str]:
        """Every language someone on the team answers in, in first-seen order."""
        seen: dict[str, None] = {}
        for s in self.staff:
            for lang in s.languages:
                seen.setdefault(lang, None)
        return list(seen)

    @property
    def default_language(self) -> str:
        """Used when a ticket's language is unknown: English if the team covers it."""
        langs = self.languages
        return "English" if "English" in langs or not langs else langs[0]

    def match_language(self, value: str | None) -> str | None:
        """The team's spelling of `value` (case-insensitive), or None when nobody covers it."""
        key = (value or "").strip().casefold()
        return next((lang for lang in self.languages if lang.casefold() == key), None) if key else None

    def match_tier(self, value: str | None) -> str | None:
        """The team's spelling of a CRM tier (case-insensitive), or None when unknown."""
        key = (value or "").strip().casefold()
        return next((t for t in self.tiers if t.casefold() == key), None) if key else None

    def find_staff(self, staff_id: str | None) -> Staff | None:
        return next((s for s in self.staff if s.id == staff_id), None)

    def is_supervisor(self, staff_id: str | None) -> bool:
        """Supervisors are the people listed in fallback_supervisors."""
        return staff_id is not None and staff_id in self.fallback_supervisors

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
