"""Run the evaluation.

    python -m evals.run              offline parts: retrieval and the rule-based support check
    python -m evals.run --estimate   ceiling for the cost of a live run; sends nothing
    python -m evals.run --live       everything, against the configured model (costs money)

Add --held-out to any of them for the held-out cases instead of the original ones.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import random
import sys
import tempfile
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path

from dotenv import dotenv_values

from demo.seed import load_articles, load_team
from evals import scoring
from evals.dataset import DATA, FILES, PairCase, TicketCase, load_pairs, load_tickets, pick, problems, section_key
from evals.fake import FakeClient
from evals.metering import HARD_CAP_USD, BudgetExceeded, Meter, MeteredClient, step
from evals.report import live_markdown, offline_markdown
from support_desk.ai import prompts
from support_desk.ai.llm_model import LLMModel
from support_desk.ai.providers import DEFAULTS, AnthropicProvider, ModelConfigError, ModelError, build_provider
from support_desk.connectors.kb_folder import FolderKnowledgeBase, cap_query
from support_desk.models import Article, Message, Passage, SearchHit, TeamConfig, Ticket
from support_desk.rules.support_check import unsupported_wording
from support_desk.service import SEARCH_FETCH, SEARCH_LIMIT, prepare_blocks

ROOT = Path(__file__).parent.parent
RESULTS = Path(__file__).parent / "results"
ENV_KEYS = ("ANTHROPIC_API_KEY", "SUPPORT_DESK_LLM_MODEL", "SUPPORT_DESK_LLM_TIMEOUT")
BATCH = 4  # claims per support-check call: the most paragraphs the drafting prompt normally allows
FATAL = {"AuthenticationError", "PermissionDeniedError", "NotFoundError"}  # every further call would fail too
NOW = datetime(2026, 1, 5, 9, 0, tzinfo=UTC)


class Stop(Exception):
    """A problem the person running the eval has to fix."""


# ----------------------------------------------------------------------- offline

def write_articles(folder: Path, articles: Sequence[Article]) -> None:
    """The demo articles in the Markdown format the live knowledge base reads."""
    for a in articles:
        body = "\n\n".join(f"## {p.heading}\n\n{p.text}" for p in a.passages)
        (folder / f"{a.id}.md").write_text(
            f"---\nid: {a.id}\nsection: {a.section}\n---\n\n# {a.title}\n\n{body}\n", encoding="utf-8"
        )


async def retrieve(tickets: Sequence[TicketCase]) -> dict[str, list[SearchHit]]:
    """The passages the drafting model would get, with the query and limits of Desk._draft."""
    with tempfile.TemporaryDirectory() as tmp:
        write_articles(Path(tmp), load_articles())
        kb = FolderKnowledgeBase(tmp)
        out = {}
        for c in tickets:
            found = await kb.search(cap_query(f"{c.subject}\n{c.body}"), limit=SEARCH_FETCH)
            out[c.id] = [h for h in found if h.article.audience == "public"][:SEARCH_LIMIT]
        return out


def keys(hits: Sequence[SearchHit]) -> list[str]:
    return [section_key(h.article, h.passage) for h in hits]


def rule_reasons(pairs: Sequence[PairCase], team: TeamConfig) -> dict[str, list[str]]:
    return {p.id: unsupported_wording(p.claim, p.source.text, team.commitment_words) for p in pairs}


def offline(
    tickets: Sequence[TicketCase], pairs: Sequence[PairCase], hits: Mapping[str, Sequence[SearchHit]], team: TeamConfig
) -> dict:
    rows = [scoring.score_retrieval(c, keys(hits[c.id])) for c in tickets if c.sections]
    reasons = rule_reasons(pairs, team)
    return {
        "retrieval": scoring.summarise_retrieval(rows, {c.id: len(hits[c.id]) for c in tickets if not c.sections}),
        "rule_check": scoring.summarise_support(pairs, {i: bool(r) for i, r in reasons.items()}),
        "rule_check_reasons": {i: r for i, r in reasons.items() if r},
    }


# -------------------------------------------------------------------------- live

def make_ticket(case: TicketCase, team: TeamConfig) -> Ticket:
    """The ticket as the desk would hold it after a correct classification.

    A language nobody covers becomes the team's default language, as in the desk's intake.
    """
    inquiry, skill = case.labels[0]
    return Ticket(
        id=case.id, external_id=case.id, subject=case.subject, preview="", customer_name=case.name,
        customer_email="customer@example.test", inquiry=inquiry, skill=skill,
        language=team.match_language(case.language) or team.default_language,
        tier=team.default_tier, priority=case.priority[0], owner=team.staff[0].id, created_at=NOW,
        messages=[Message(sender="customer", text=case.body, time=NOW)],
    )


class LiveRun:
    """Every model step on every case. A case is answered, failed (scored as wrong) or, once the cap is
    reached, not run (left out, and the report says it is incomplete)."""

    def __init__(self, model: LLMModel, team: TeamConfig, concurrency: int):
        self.model, self.team = model, team
        self.gate = asyncio.Semaphore(concurrency)
        self.errors: dict[str, str] = {}
        self.not_run: list[str] = []

    async def call(self, name: str, case_id: str, make):
        """The result, or None after a model error. BudgetExceeded passes through."""
        async with self.gate:
            step.set(name)
            try:
                return await make()
            except ModelError as exc:
                cause = exc.__cause__
                if isinstance(cause, BudgetExceeded):
                    self.not_run.append(f"{name}:{case_id}")
                    raise cause from None
                if type(cause).__name__ in FATAL:
                    raise Stop(
                        f"The API refused the request ({type(cause).__name__}). Check the key and the model name."
                    ) from None
                self.errors[f"{name}:{case_id}"] = str(exc)
                return None

    async def classify(self, case: TicketCase) -> dict:
        got = await self.call(
            "classify", case.id, lambda: self.model.classify(case.body, case.subject, self.team)
        )
        return scoring.score_classification(case, got, self.team)

    async def draft(self, case: TicketCase, hits: Sequence[SearchHit]) -> dict:
        ticket = make_ticket(case, self.team)
        result = await self.call("draft", case.id, lambda: self.model.draft(ticket, list(hits)))
        if result is None:
            return scoring.score_draft(case, keys(hits), None)
        # The same preparation and checks as Desk._draft.
        blocks = [] if result.unsupported else prepare_blocks(result.blocks, hits, self.team.commitment_words)
        verdicts = None
        if blocks:
            pairs = [(b.text, Passage(heading=b.source_heading or "", text=b.snapshot or "")) for b in blocks]
            verdicts = await self.call("check draft", case.id, lambda: self.model.check_support(pairs))
        by_id = {h.article.id: h.article for h in hits}
        return scoring.score_draft(case, keys(hits), [
            {
                "text": b.text, "section": section_key(by_id[b.article_id], b.passage),
                "rule_flag": b.check_note, "ai_supported": verdicts[i].supported if verdicts else None,
                "ai_note": verdicts[i].note if verdicts else None,
                "flagged": b.needs_recheck or bool(verdicts and not verdicts[i].supported),
            }
            for i, b in enumerate(blocks)
        ])

    async def check_batch(self, batch: Sequence[PairCase]) -> dict[str, dict | None]:
        got = await self.call(
            "support check", "+".join(p.id for p in batch),
            lambda: self.model.check_support([(p.claim, p.source) for p in batch]),
        )
        return {p.id: got[i].model_dump() if got else None for i, p in enumerate(batch)}

    async def recheck(self, pair: PairCase) -> dict[str, dict | None]:
        got = await self.call(
            "recheck", pair.id, lambda: self.model.recheck(pair.claim, pair.source)
        )
        return {pair.id: got.model_dump() if got else None}

    async def gather(self, jobs) -> list:
        """Results of the jobs that ran; the ones the cap stopped are in `not_run`."""
        done = await asyncio.gather(*(self._quiet(j) for j in jobs))
        return [r for r in done if r is not None]

    @staticmethod
    async def _quiet(job):
        try:
            return await job
        except BudgetExceeded:
            return None


def batches(pairs: Sequence[PairCase]) -> list[list[PairCase]]:
    """Shuffled with a fixed seed, so a batch mixes supported and unsupported claims."""
    order = list(pairs)
    random.Random(7).shuffle(order)
    return [order[i:i + BATCH] for i in range(0, len(order), BATCH)]


async def run_model_steps(
    model: LLMModel, tickets: Sequence[TicketCase], pairs: Sequence[PairCase],
    hits: Mapping[str, Sequence[SearchHit]], team: TeamConfig, concurrency: int,
) -> dict:
    run = LiveRun(model, team, concurrency)
    classified = await run.gather([run.classify(c) for c in tickets])
    drafted = await run.gather([run.draft(c, hits[c.id]) for c in tickets])
    in_batches = _merge(await run.gather([run.check_batch(b) for b in batches(pairs)]))
    single = _merge(await run.gather([run.recheck(p) for p in pairs]))
    rules = {i: bool(r) for i, r in rule_reasons(pairs, team).items()}

    def check(verdicts: dict[str, dict | None]) -> dict:
        done = [p for p in pairs if p.id in verdicts]
        flagged = {p.id: None if verdicts[p.id] is None else not verdicts[p.id]["supported"] for p in done}
        return {
            "rules": scoring.summarise_support(done, rules),
            "ai": scoring.summarise_support(done, flagged),
            "combined": scoring.summarise_support(done, scoring.combine(rules, flagged)),
        }

    return {
        "complete": not run.not_run, "not_run": run.not_run, "errors": run.errors,
        "classification": scoring.summarise_classification(classified),
        "drafting": scoring.summarise_drafts(drafted),
        "support_check": check(in_batches), "recheck": check(single),
        "cases": {
            "classification": classified, "drafting": drafted, "support_check": in_batches, "recheck": single,
        },
    }


def _merge(parts: Sequence[dict]) -> dict:
    return {k: v for part in parts for k, v in part.items()}


# ------------------------------------------------------------------ command line

def settings(root: Path = ROOT, environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """The key, model and timeout: from the environment, else from the git-ignored .env file."""
    environ = os.environ if environ is None else environ
    file = dotenv_values(root / ".env") if (root / ".env").is_file() else {}
    return {k: v for k in ENV_KEYS if (v := (environ.get(k) or file.get(k) or "").strip())}


def live_model(env: Mapping[str, str], cap: float) -> tuple[LLMModel, Meter]:
    """The application's own provider, with its SDK client wrapped by the meter."""
    if not env.get("ANTHROPIC_API_KEY"):
        raise Stop("ANTHROPIC_API_KEY is not set. Put it in .env (git-ignored) or in the environment.")
    meter = Meter(env.get("SUPPORT_DESK_LLM_MODEL") or DEFAULTS["anthropic"]["model"], cap)
    provider = build_provider({**env, "SUPPORT_DESK_LLM_PROVIDER": "anthropic"})
    provider.client = MeteredClient(provider.client, meter)
    return LLMModel(provider), meter


def fingerprint(held_out: bool = False) -> str:
    """Changes when the cases or the prompts change, so two result files can be compared safely."""
    texts = [(DATA / n).read_text(encoding="utf-8") for n in FILES[held_out]]
    texts += [prompts.CLASSIFY_SYSTEM, prompts.DRAFT_SYSTEM, prompts.SUPPORT_SYSTEM, prompts.RECHECK_SYSTEM]
    return hashlib.sha256("\0".join(texts).encode("utf-8")).hexdigest()[:12]


def save(name: str, data: dict, text: str) -> Path:
    RESULTS.mkdir(exist_ok=True)
    path = RESULTS / f"{name}.json"
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    (RESULTS / f"{name}.md").write_text(text, encoding="utf-8")
    return path


def parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="python -m evals.run", description="Evaluate the desk's AI steps.")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--live", action="store_true", help="call the model (costs money)")
    mode.add_argument("--estimate", action="store_true", help="print a cost ceiling for --live; sends nothing")
    p.add_argument("--held-out", action="store_true", help="the held-out cases instead of the original ones")
    p.add_argument("--limit", type=int, help="smoke run: this many tickets and this many claims")
    p.add_argument("--max-usd", type=float, default=HARD_CAP_USD, help="spending cap, at most 5 (default)")
    p.add_argument("--concurrency", type=int, default=4, choices=range(1, 9), help="requests at a time (default 4)")
    args = p.parse_args(argv)
    if args.limit is not None and args.limit < 1:
        p.error("--limit must be at least 1")
    if not 0 < args.max_usd <= HARD_CAP_USD:
        p.error("--max-usd must be above 0 and at most 5")
    return args


async def main_async(args: argparse.Namespace) -> None:
    team = load_team()
    tickets, pairs = load_tickets(args.held_out), load_pairs(args.held_out)
    if bad := problems(tickets, pairs, team):
        raise Stop("The labels do not fit the demo data:\n" + "\n".join(bad))
    tickets, pairs = pick(tickets, args.limit), pick(pairs, args.limit)
    hits = await retrieve(tickets)
    offline_part = offline(tickets, pairs, hits, team)
    suffix = "-held-out" if args.held_out else ""

    if not args.live and not args.estimate:
        text = offline_markdown(offline_part, len(tickets), len(pairs), args.held_out)
        print(text)
        if args.limit is None:
            print(f"Written to {save('offline' + suffix, offline_part, text)}")
        return

    if args.estimate:
        name = settings().get("SUPPORT_DESK_LLM_MODEL") or DEFAULTS["anthropic"]["model"]
        meter = Meter(name, HARD_CAP_USD, attempts=1)
        model = LLMModel(AnthropicProvider(name, client=MeteredClient(FakeClient(), meter)))
        await run_model_steps(model, tickets, pairs, hits, team, args.concurrency)
        print(
            f"{len(meter.calls)} calls to {name}, at most {meter.ceiling:.3f} USD without retries and "
            f"{2 * meter.ceiling:.3f} USD if every call were retried.\nThis is a ceiling, not a forecast: every byte "
            "sent counted as a token, every output allowance used in full, every ticket drafted. Nothing was sent."
        )
        return

    model, meter = live_model(settings(), args.max_usd)
    print(f"Running {len(tickets)} tickets and {len(pairs)} claims against {model.name}, cap {meter.cap:.2f} USD.")
    started = datetime.now(UTC)
    result = {
        "model": model.name, "started": started.isoformat(timespec="seconds"),
        "fingerprint": fingerprint(args.held_out),
        "smoke_run": args.limit is not None, "held_out": args.held_out, "tickets": len(tickets), "pairs": len(pairs),
        "concurrency": args.concurrency, "offline": offline_part,
        **await run_model_steps(model, tickets, pairs, hits, team, args.concurrency),
        "usage": meter.summary(),
    }
    text = live_markdown(result)
    print(text)
    kind = ("smoke" if args.limit is not None else "live") + suffix
    print(f"Written to {save(f'{kind}-{started:%Y%m%d-%H%M%S}', result, text)}")


def main(argv: Sequence[str] | None = None) -> None:
    args = parse_args(argv)
    try:
        asyncio.run(main_async(args))
    except (Stop, ModelConfigError, ValueError) as exc:
        sys.exit(str(exc))


if __name__ == "__main__":
    main()
