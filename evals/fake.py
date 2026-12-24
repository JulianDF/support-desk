"""A client that answers in the right shape without a model: for the tests and the cost ceiling only.

Its answers say nothing about quality. `--estimate` prints only cost, and no result file is written.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from types import SimpleNamespace


def filler(system: str, user: str, schema: dict) -> dict:
    """Schema-shaped answers of generous size, so the follow-up support check is sized generously too."""
    keys = set(schema["properties"])
    if "blocks" in keys:
        block = {"text": "x" * 800, "quote": ""}
        return {"unsupported": False, "blocks": [{**block, "passage": n} for n in range(1, 5)]}
    if "results" in keys:
        claims = len(re.findall(r"<item number=", user))
        return {"results": [{"claim": n, "supported": True, "note": ""} for n in range(1, claims + 1)]}
    if "inquiry" in keys:
        out = {k: schema["properties"][k]["enum"][0] for k in ("inquiry", "priority", "language")}
        skill = re.search(rf"- {re.escape(out['inquiry'])}: skills = ([^,\n]+)", user).group(1)
        return {**out, "skill": skill, "confidence": 0, "reason": ""}
    return {"supported": True, "note": ""}


class FakeClient:
    """Enough of AsyncAnthropic for MeteredClient. `answer(system, user, schema)` may raise."""

    def __init__(self, answer: Callable[[str, str, dict], dict] = filler, usage: tuple[int, int] = (0, 0)):
        self.answer, self.usage = answer, usage
        self.requests: list[dict] = []
        self.messages = SimpleNamespace(with_raw_response=self)

    async def create(self, **request):
        self.requests.append(request)
        schema = request["output_config"]["format"]["schema"]
        body = json.dumps(self.answer(request["system"], request["messages"][0]["content"], schema))
        message = SimpleNamespace(
            stop_reason="end_turn", content=[SimpleNamespace(type="text", text=body)],
            usage=SimpleNamespace(input_tokens=self.usage[0], output_tokens=self.usage[1]),
        )

        async def parse():
            return message

        return SimpleNamespace(parse=parse, retries_taken=0)
