"""The labelled cases: loading and validation against the demo knowledge base and team file."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Literal, TypeVar

import yaml
from pydantic import BaseModel, ConfigDict

from demo.seed import load_articles
from support_desk.ai.llm_model import OTHER_LANGUAGE
from support_desk.models import Article, Passage, TeamConfig

DATA = Path(__file__).parent / "data"
CATEGORIES = ("supported", "negated", "wrong_number", "invented", "unrelated", "commitment")
T = TypeVar("T")


class TicketCase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    group: str
    name: str
    subject: str
    body: str
    labels: list[tuple[str, str]]
    priority: list[str]
    language: str
    answerable: Literal["yes", "no", "either"]
    sections: list[str] = []
    also_ok: list[str] = []
    must_not_contain: list[str] = []
    why: str = ""

    @property
    def ambiguous(self) -> bool:
        return len(self.labels) > 1 or len(self.priority) > 1 or self.answerable == "either"


class PairCase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    category: Literal["supported", "negated", "wrong_number", "invented", "unrelated", "commitment"]
    section: str
    claim: str

    @property
    def supported(self) -> bool:
        return self.category == "supported"


def section_key(article: Article, passage: int) -> str:
    return f"{article.id}/{article.passages[passage].heading}"


def sections() -> dict[str, Passage]:
    """Every citable section of the demo knowledge base, as "<article id>/<heading>"."""
    return {section_key(a, i): p for a in load_articles() for i, p in enumerate(a.passages)}


def _load(name: str) -> list[dict]:
    return yaml.safe_load((DATA / name).read_text(encoding="utf-8"))


def load_tickets() -> list[TicketCase]:
    return [TicketCase.model_validate(x) for x in _load("tickets.yaml")]


def load_pairs() -> list[PairCase]:
    return [PairCase.model_validate(x) for x in _load("support_pairs.yaml")]


def problems(tickets: Sequence[TicketCase], pairs: Sequence[PairCase], team: TeamConfig) -> list[str]:
    """Everything wrong with the labels; empty when they fit the knowledge base and the team file."""
    known = sections()
    out: list[str] = []
    ids = [c.id for c in [*tickets, *pairs]]
    out += [f"duplicate id {i}" for i in sorted({i for i in ids if ids.count(i) > 1})]
    for c in tickets:
        if not c.labels or not c.priority:
            out.append(f"{c.id}: needs at least one label and one priority")
        for inquiry, skill in c.labels:
            if skill not in team.inquiry_types.get(inquiry, []):
                out.append(f"{c.id}: unknown label {inquiry} / {skill}")
        out += [f"{c.id}: unknown priority {p}" for p in c.priority if p not in team.priorities]
        if c.language not in (*team.languages, OTHER_LANGUAGE):
            out.append(f"{c.id}: unknown language {c.language}")
        out += [f"{c.id}: unknown section {s}" for s in [*c.sections, *c.also_ok] if s not in known]
        if (c.answerable == "no") != (not c.sections):
            out.append(f"{c.id}: sections must be given exactly when the ticket can be answered")
        if c.ambiguous != bool(c.why):
            out.append(f"{c.id}: `why` must be given exactly when several answers are accepted")
    out += [f"{c.id}: unknown section {c.section}" for c in pairs if c.section not in known]
    return out


def pick(items: Sequence[T], limit: int | None) -> list[T]:
    """All items, or `limit` of them spread evenly over the list (a smoke run then sees every kind)."""
    if limit is None or limit >= len(items):
        return list(items)
    return [items[i * len(items) // limit] for i in range(limit)]
