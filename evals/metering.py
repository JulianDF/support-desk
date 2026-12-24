"""Token, latency and cost accounting around the provider's own client, with a hard spending cap.

The application's provider keeps its prompts, schemas, timeout and retry; only its SDK client is wrapped.
Before a request leaves, its worst possible cost is reserved: every byte sent counted as one token, the
full `max_tokens` as output, and every attempt the SDK may make. A request that does not fit under the cap
is not sent. After the answer the reservation is replaced by the reported usage. Attempts that failed report
no usage, so they stay charged at the worst case.
"""

from __future__ import annotations

import json
import time
from contextvars import ContextVar
from typing import Any

from evals.scoring import percentile
from support_desk.ai.providers import MAX_RETRIES

HARD_CAP_USD = 5.0
PRICES_SOURCE = "https://platform.claude.com/docs/en/about-claude/pricing"
PRICES_CHECKED = "2026-12-24"
# USD per million tokens (input, output), Claude API, standard tier. Haiku 5.5: prompts up to 100,000 tokens.
PRICES = {
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-sonnet-5-6": (2.00, 10.00),
    "claude-opus-5-6": (4.00, 20.00),
}
MAX_PROMPT_TOKENS = 100_000  # longer prompts have other prices on Haiku 5.5; no eval prompt comes near
OVERHEAD_TOKENS = 1000  # allowance for what the API adds around the prompt and the output schema

step: ContextVar[str] = ContextVar("eval_step", default="other")


class BudgetExceeded(RuntimeError):
    """The next request could take the run over its cap, so it was not sent."""


class Meter:
    def __init__(self, model: str, cap_usd: float = HARD_CAP_USD, attempts: int = 1 + MAX_RETRIES):
        if model not in PRICES:
            raise ValueError(f"No price on file for {model!r}. Known models: {', '.join(PRICES)}.")
        if not 0 < cap_usd <= HARD_CAP_USD:
            raise ValueError(f"The cap must be above 0 and at most {HARD_CAP_USD:.0f} USD.")
        self.model, self.cap, self.attempts = model, cap_usd, attempts
        self.spent = 0.0  # reported usage, priced
        self.unreported = 0.0  # worst case of attempts that reported no usage
        self.reserved = 0.0  # requests in flight
        self.ceiling = 0.0  # worst case of everything sent, one attempt each
        self.calls: list[dict] = []

    def price(self, tokens_in: int, tokens_out: int) -> float:
        p_in, p_out = PRICES[self.model]
        return (tokens_in * p_in + tokens_out * p_out) / 1e6

    def worst_case(self, request: dict) -> float:
        """Cost of one attempt if every byte were a token and the whole output allowance were used."""
        sent = json.dumps(
            [request.get("system"), request.get("messages"), request.get("output_config")], ensure_ascii=False
        )
        tokens = len(sent.encode("utf-8")) + OVERHEAD_TOKENS
        if tokens > MAX_PROMPT_TOKENS:
            raise BudgetExceeded("The prompt is longer than the price table covers.")
        return self.price(tokens, request["max_tokens"])

    def reserve(self, request: dict) -> float:
        """Worst case of one attempt; the reservation covers all attempts."""
        one = self.worst_case(request)
        if self.spent + self.unreported + self.reserved + one * self.attempts > self.cap:
            raise BudgetExceeded(f"The next request could exceed the cap of {self.cap:.2f} USD.")
        self.reserved += one * self.attempts
        self.ceiling += one
        return one

    def settle(self, one: float, seconds: float, usage: Any = None, retries: int = 0) -> None:
        self.reserved -= one * self.attempts
        call = {"step": step.get(), "seconds": round(seconds, 3), "ok": usage is not None, "retries": retries}
        if usage is None:
            self.unreported += one * self.attempts
        else:
            # Caching is not used; cached tokens are counted at the full input price should any appear.
            tokens_in = usage.input_tokens + sum(
                getattr(usage, k, None) or 0 for k in ("cache_creation_input_tokens", "cache_read_input_tokens")
            )
            cost = self.price(tokens_in, usage.output_tokens)
            self.spent += cost
            self.unreported += one * retries
            call |= {"input_tokens": tokens_in, "output_tokens": usage.output_tokens, "usd": cost}
        self.calls.append(call)

    def summary(self) -> dict:
        steps = {}
        for name in sorted({c["step"] for c in self.calls}):
            calls = [c for c in self.calls if c["step"] == name]
            answered = [c for c in calls if c["ok"]]
            seconds = [c["seconds"] for c in answered]
            steps[name] = {
                "calls": len(calls), "failed": len(calls) - len(answered),
                "retried": sum(1 for c in calls if c["retries"]),
                "median_seconds": percentile(seconds, 0.5), "p95_seconds": percentile(seconds, 0.95),
                "input_tokens": sum(c["input_tokens"] for c in answered),
                "output_tokens": sum(c["output_tokens"] for c in answered),
                "usd": round(sum(c["usd"] for c in answered), 6),
            }
        return {
            "steps": steps, "usd": round(self.spent, 6), "usd_worst_case_of_failed_attempts": round(self.unreported, 6),
            "cap_usd": self.cap, "prices_usd_per_mtok": dict(zip(("input", "output"), PRICES[self.model], strict=True)),
            "prices_source": PRICES_SOURCE, "prices_checked": PRICES_CHECKED,
        }


class MeteredClient:
    """Stands in for the SDK client inside the provider: `client.messages.create(...)`."""

    def __init__(self, inner: Any, meter: Meter):
        self.inner, self.meter = inner, meter
        self.messages = self

    async def create(self, **request: Any) -> Any:
        one = self.meter.reserve(request)
        start = time.perf_counter()
        usage, retries = None, 0
        try:
            raw = await self.inner.messages.with_raw_response.create(**request)
            response = await raw.parse()
            usage, retries = response.usage, raw.retries_taken
            return response
        finally:
            self.meter.settle(one, time.perf_counter() - start, usage, retries)
