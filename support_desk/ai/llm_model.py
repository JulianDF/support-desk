"""LLMModel: the Model protocol (spec section 6) on top of a provider."""

from __future__ import annotations

from support_desk.ai import prompts
from support_desk.ai.providers import ModelError, Provider
from support_desk.models import (
    Classification,
    DraftBlock,
    DraftResult,
    Passage,
    RecheckVerdict,
    SearchHit,
    TeamConfig,
    Ticket,
)

_STR = {"type": "string"}


def _obj(props: dict) -> dict:
    return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}


DRAFT_SCHEMA = _obj(
    {
        "unsupported": {"type": "boolean"},
        "blocks": {"type": "array", "items": _obj({"text": _STR, "passage": {"type": "integer"}})},
    }
)
RECHECK_SCHEMA = _obj({"supported": {"type": "boolean"}, "note": _STR})


def classify_schema(team: TeamConfig) -> dict:
    skills = sorted({s for group in team.inquiry_types.values() for s in group})
    return _obj(
        {
            "inquiry": {"type": "string", "enum": list(team.inquiry_types)},
            "skill": {"type": "string", "enum": skills},
            "priority": {"type": "string", "enum": list(team.priorities)},
            "language": _STR,
            "confidence": {"type": "integer"},
            "reason": _STR,
        }
    )


class LLMModel:
    def __init__(self, provider: Provider):
        self.provider = provider
        self.name = f"{provider.name}:{provider.model}"

    async def classify(self, ticket_text: str, subject: str, team: TeamConfig) -> Classification:
        data = await self.provider.complete_json(
            prompts.CLASSIFY_SYSTEM, prompts.classify_user(subject, ticket_text, team), classify_schema(team), 1500
        )
        inquiry, skill, priority = data.get("inquiry"), data.get("skill"), data.get("priority")
        if inquiry not in team.inquiry_types:
            raise ModelError(f"The model suggested an unknown inquiry type: {inquiry!r}")
        if skill not in team.inquiry_types[inquiry]:
            raise ModelError(f"The model suggested a skill that does not belong to {inquiry}: {skill!r}")
        if priority not in team.priorities:
            raise ModelError(f"The model suggested an unknown priority: {priority!r}")
        language = data.get("language")
        if not isinstance(language, str) or not language.strip():
            raise ModelError("The model returned no language.")
        conf = data.get("confidence")
        if isinstance(conf, bool) or not isinstance(conf, (int, float)):
            raise ModelError("The model returned no confidence.")
        reason = data.get("reason")
        return Classification(
            inquiry=inquiry,
            skill=skill,
            priority=priority,
            language=language.strip(),
            confidence=max(0, min(100, int(conf))),
            reason=reason.strip() if isinstance(reason, str) else "",
        )

    async def draft(self, ticket: Ticket, hits: list[SearchHit]) -> DraftResult:
        if not hits:
            return DraftResult(blocks=[], unsupported=True)
        data = await self.provider.complete_json(
            prompts.DRAFT_SYSTEM, prompts.draft_user(ticket, hits), DRAFT_SCHEMA, 6000
        )
        raw = data.get("blocks")
        if not isinstance(raw, list):
            raise ModelError("The model returned no list of blocks.")
        blocks: list[DraftBlock] = []
        if data.get("unsupported") is not True:
            for item in raw:
                if not isinstance(item, dict):
                    continue
                text, num = item.get("text"), item.get("passage")
                if not isinstance(text, str) or not text.strip():
                    continue
                if isinstance(num, bool) or not isinstance(num, int) or not 1 <= num <= len(hits):
                    continue  # citation outside the supplied hits: dropped
                hit = hits[num - 1]
                # The same passage must not back two blocks: merge the later text into the first block.
                same = next(
                    (b for b in blocks if b.article_id == hit.article.id and b.passage == hit.passage), None
                )
                if same is not None:
                    same.text = f"{same.text} {text.strip()}"
                    continue
                blocks.append(DraftBlock(text=text.strip(), article_id=hit.article.id, passage=hit.passage))
        return DraftResult(blocks=blocks, closing="", unsupported=not blocks)

    async def recheck(self, claim: str, passage: Passage) -> RecheckVerdict:
        data = await self.provider.complete_json(
            prompts.RECHECK_SYSTEM, prompts.recheck_user(claim, passage.heading, passage.text), RECHECK_SCHEMA, 1000
        )
        supported, note = data.get("supported"), data.get("note")
        if not isinstance(supported, bool):
            raise ModelError("The model returned no verdict.")
        return RecheckVerdict(supported=supported, note=(note.strip() if isinstance(note, str) else "")[:300])
