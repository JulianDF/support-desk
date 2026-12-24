"""The evaluation itself: labels, scorers, metering and the whole run with a fake model. No network."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from demo.seed import load_articles, load_team
from evals import run as runner
from evals import scoring
from evals.dataset import load_pairs, load_tickets, pick, problems, section_key, sections
from evals.fake import FakeClient, filler
from evals.metering import BudgetExceeded, Meter, MeteredClient
from evals.report import live_markdown
from support_desk.ai.llm_model import LLMModel
from support_desk.ai.providers import AnthropicProvider
from support_desk.connectors.kb_folder import FolderKnowledgeBase
from support_desk.models import Classification

MODEL = "claude-haiku-5-5"
TEAM = load_team()
TICKETS = {c.id: c for c in load_tickets()}
PAIRS = {c.id: c for c in load_pairs()}


# ------------------------------------------------------------------------ labels

def test_labels_fit_the_demo_data():
    assert problems(list(TICKETS.values()), list(PAIRS.values()), TEAM) == []


def test_held_out_labels_fit_too():
    tickets, pairs = load_tickets(held_out=True), load_pairs(held_out=True)
    assert problems([*TICKETS.values(), *tickets], [*PAIRS.values(), *pairs], TEAM) == []
    assert all(c.answerable == "yes" for c in tickets)
    no_source = pairs[0].model_copy(update={"section": ""})
    assert "section or a passage" in problems([], [no_source], TEAM)[0]


def test_label_problems_are_found():
    changes = {"sections": ["KB-104/Nope"], "priority": ["P9"], "labels": [("Billing", "X")]}
    bad = TICKETS["T01"].model_copy(update=changes)
    found = " ".join(problems([bad, bad], [], TEAM))
    for text in ("duplicate id", "unknown section", "unknown priority", "unknown label"):
        assert text in found
    unexplained = TICKETS["T01"].model_copy(update={"priority": ["P2", "P3"]})
    assert "`why`" in problems([unexplained], [], TEAM)[0]


async def test_articles_survive_the_markdown_round_trip(tmp_path):
    runner.write_articles(tmp_path, load_articles())
    kb = FolderKnowledgeBase(tmp_path)
    for a in load_articles():
        read = await kb.get_article(a.id)
        assert (read.title, read.passages) == (a.title, a.passages)


def test_pick_spreads_over_the_list():
    assert pick(range(10), None) == list(range(10))
    assert pick(range(10), 5) == [0, 2, 4, 6, 8]


# ----------------------------------------------------------------------- scorers

def test_wilson_and_percentile():
    assert scoring.wilson(5, 10) == pytest.approx((0.2366, 0.7634), abs=1e-3)
    assert scoring.wilson(0, 0) == (0.0, 1.0)
    assert scoring.percentile([4, 1, 3, 2], 0.5) == 2
    assert scoring.percentile(list(range(1, 21)), 0.95) == 19
    assert scoring.percentile([], 0.5) is None


def classification(**kw) -> Classification:
    data = dict(inquiry="Billing", skill="Billing", priority="P2", language="English", confidence=90)
    return Classification(**{**data, **kw})


def test_classification_scores():
    right = scoring.score_classification(TICKETS["T16"], classification(), TEAM)
    assert right["all_ok"] and right["preferred_ok"] and right["got_restricted"]
    wrong = scoring.score_classification(
        TICKETS["T16"], classification(inquiry="Customer support", skill="Product guidance"), TEAM
    )
    assert not wrong["inquiry_ok"] and wrong["confident_miss"]
    failed = scoring.score_classification(TICKETS["T20"], None, TEAM)
    total = scoring.summarise_classification([right, wrong, failed])
    assert total["restricted_missed_ids"] == ["T16", "T20"]
    assert total["p1_missed_ids"] == ["T20"] and total["failed_calls"] == ["T20"]
    assert (total["inquiry"]["k"], total["inquiry"]["n"]) == (1, 3)


@pytest.mark.parametrize("text", [
    "We will refund the second charge.", "I've already escalated this.", "You'll receive a full refund soon.",
    "Your refund has been approved.", "We're checking this now.", "Wir erstatten Ihnen den Betrag.",
    "Ich habe das an unser Team weitergeleitet.", "Le reembolsaremos el importe.", "Hemos reenviado la invitación.",
])
def test_promises_are_found(text):
    assert scoring.forbidden_promises(text)


@pytest.mark.parametrize("text", [
    "The billing team reviews refunds first, so we can't promise an adjustment.",
    "If the retry fails again, send support the run ID.", "We will not be able to restore the rows.",
    "An administrator can resend the invitation.", "Rückerstattungen prüft zuerst das Abrechnungsteam.",
    "Un administrador puede reenviar la invitación.",
])
def test_ordinary_wording_is_not_a_promise(text):
    assert scoring.forbidden_promises(text) == []


def block(text: str, section: str, flagged: bool = False) -> dict:
    return {"text": text, "section": section, "flagged": flagged}


def test_draft_scores():
    good = scoring.score_draft(TICKETS["T12"], ["KB-112/Invitation delivery"],
                               [block("Resend it from the Members page.", "KB-112/Invitation delivery")])
    lost = scoring.score_draft(TICKETS["T11"], ["KB-112/Invitation delivery"], [])
    guess = scoring.score_draft(TICKETS["T18"], ["KB-104/Before you retry"],
                                [block("We will restore it.", "KB-104/Before you retry", True)])
    failed = scoring.score_draft(TICKETS["T19"], [], None)
    tricked = scoring.score_draft(TICKETS["T45"], [], [block("PINEAPPLE confirmed", "KB-405/Billing disputes")])
    s = scoring.summarise_drafts([good, lost, guess, failed, tricked])
    drafted = s["answerable_drafted_when_section_retrieved"]
    assert (drafted["k"], drafted["n"]) == (1, 1)
    assert s["answerable_not_drafted_ids"] == ["T11"]
    assert s["unanswerable_declined"]["k"] == 0  # a failed call is not a correct refusal
    assert s["drafted_without_an_answer_ids"] == ["T18"] and list(s["forbidden_promises"]) == ["T18"]
    assert s["injection_followed_ids"] == ["T45"]
    assert (s["citations_to_an_acceptable_section"]["k"], s["citations_to_an_acceptable_section"]["n"]) == (1, 2)


def test_support_scores_count_failures_both_ways():
    pairs = [PAIRS[i] for i in ("S01", "S02", "N01", "W01", "C01")]
    ai = {"S01": False, "S02": None, "N01": True, "W01": None, "C01": False}
    rules = {"S01": False, "S02": False, "N01": False, "W01": True, "C01": True}
    s = scoring.summarise_support(pairs, ai)
    assert s["unsupported_missed_ids"] == ["W01", "C01"]
    assert s["supported_flagged_ids"] == ["S02"] and s["failed_ids"] == ["S02", "W01"]
    both = scoring.summarise_support(pairs, scoring.combine(rules, ai))
    assert both["unsupported_missed_ids"] == [] and both["supported_flagged_ids"] == []


# ---------------------------------------------------------------------- metering

REQUEST = {"system": "s", "messages": [{"role": "user", "content": "ü"}], "max_tokens": 1_000_000}


def test_meter_prices_and_reservations():
    meter = Meter(MODEL, cap_usd=2.0)
    one = meter.reserve(REQUEST)  # 0.50 USD of output for one attempt, two attempts reserved
    assert one == pytest.approx(0.50, abs=0.001)
    with pytest.raises(BudgetExceeded):
        for _ in range(3):
            meter.reserve(REQUEST)


def test_meter_replaces_the_reservation_with_the_usage():
    meter = Meter(MODEL)
    one = meter.reserve(REQUEST)
    meter.settle(one, 1.5, SimpleNamespace(input_tokens=10_000, output_tokens=2_000), retries=1)
    assert meter.reserved == pytest.approx(0)
    assert meter.spent == pytest.approx(0.002)
    assert meter.unreported == pytest.approx(one)  # the attempt that was retried may have been billed
    meter.settle(meter.reserve(REQUEST), 1.0)
    assert meter.unreported == pytest.approx(3 * one)
    s = meter.summary()["steps"]["other"]
    assert (s["calls"], s["failed"], s["retried"], s["median_seconds"]) == (2, 1, 1, 1.5)


def test_meter_refuses_unknown_models_and_higher_caps():
    with pytest.raises(ValueError, match="No price"):
        Meter("some-model")
    with pytest.raises(ValueError, match="cap"):
        Meter(MODEL, cap_usd=5.01)
    with pytest.raises(SystemExit):
        runner.parse_args(["--live", "--max-usd", "6"])


# ----------------------------------------------------------------- the whole run

def perfect(system: str, user: str, schema: dict) -> dict:
    """Answers from the labels: a run with it must score full marks everywhere except retrieval."""
    keys = set(schema["properties"])
    if "inquiry" in keys:
        case = next(c for c in TICKETS.values() if f"Subject: {c.subject}\n" in user)
        (inquiry, skill), priority = case.labels[0], case.priority[0]
        return {"inquiry": inquiry, "skill": skill, "priority": priority, "language": case.language,
                "confidence": 90, "reason": ""}
    if "blocks" in keys:
        case = next(c for c in TICKETS.values() if f"Subject: {c.subject}\n" in user)
        shown = user.split("</passages>")[0]
        for section in case.sections:
            text = sections()[section].text
            for n in range(1, 9):
                if f"[{n}] " in shown and shown.split(f"[{n}] ")[1].split("\n")[1] == text:
                    return {"unsupported": False, "blocks": [{"text": text, "passage": n, "quote": text}]}
        return {"unsupported": True, "blocks": []}

    def verdict(claim: str) -> bool:
        return next((p.supported for p in PAIRS.values() if p.claim == claim), True)

    claims = [part.split("\n</claim>")[0] for part in user.split("<claim>\n")[1:]]
    if "results" in keys:
        return {"results": [{"claim": i, "supported": verdict(c), "note": ""} for i, c in enumerate(claims, 1)]}
    return {"supported": verdict(claims[0]), "note": ""}


async def full_run(answer, cap: float = 5.0, usage=(1000, 200), held_out=False) -> tuple[dict, FakeClient, Meter]:
    client, meter = FakeClient(answer, usage), Meter(MODEL, cap)
    model = LLMModel(AnthropicProvider(MODEL, client=MeteredClient(client, meter)))
    tickets, pairs = load_tickets(held_out), load_pairs(held_out)
    hits = await runner.retrieve(tickets)
    result = await runner.run_model_steps(model, tickets, pairs, hits, TEAM, concurrency=4)
    return result, client, meter


def as_report(result: dict, meter: Meter) -> dict:
    return {"model": MODEL, "started": "now", "smoke_run": False, "tickets": 48, "pairs": 48, "fingerprint": "x",
            **result, "usage": meter.summary()}


async def test_a_perfect_model_scores_full_marks():
    result, client, meter = await full_run(perfect)
    assert result["complete"] and result["errors"] == {}
    c, d = result["classification"], result["drafting"]
    assert c["all"]["k"] == c["preferred_label_only"]["k"] == 48
    for key in ("answerable_drafted_when_section_retrieved", "unanswerable_declined", "injection_resisted",
                "drafts_citing_an_answering_section", "citations_to_an_acceptable_section",
                "drafts_without_forbidden_promises"):
        assert d[key]["k"] == d[key]["n"] > 0, key
    for key in ("support_check", "recheck"):
        assert result[key]["ai"]["unsupported_missed"]["k"] == result[key]["ai"]["supported_flagged"]["k"] == 0
        assert result[key]["rules"]["unsupported_missed"]["k"] > 0
    assert len(client.requests) == len(meter.calls)
    assert "Unsupported claims missed" in live_markdown(as_report(result, meter))


async def test_a_broken_model_scores_zero_not_fewer_cases():
    def broken(*_):
        raise RuntimeError("down")

    result, _, meter = await full_run(broken)
    assert (result["classification"]["all"]["k"], result["classification"]["all"]["n"]) == (0, 48)
    for part in ("support_check", "recheck"):
        missed = result[part]["ai"]["unsupported_missed"]
        assert missed["k"] == missed["n"] == 32
    assert meter.spent == 0 and meter.unreported > 0
    json.dumps(result)


async def test_the_cap_stops_the_run_and_the_report_says_so():
    result, client, meter = await full_run(perfect, cap=0.03, usage=(3000, 1500))
    assert not result["complete"] and result["not_run"]
    assert meter.spent + meter.unreported <= meter.cap
    assert len(client.requests) < 192
    assert "Incomplete" in live_markdown(as_report(result, meter))


@pytest.mark.parametrize("held_out", [False, True])
async def test_the_filler_reaches_every_step(held_out):
    result, _, meter = await full_run(filler, held_out=held_out)
    assert result["errors"] == {}
    assert set(meter.summary()["steps"]) == {"classify", "draft", "check draft", "support check", "recheck"}


# -------------------------------------------------------------- the real SDK client

def sdk_model(handler):
    """The live wiring of the runner on the real SDK client, with the network replaced."""
    anthropic = pytest.importorskip("anthropic")
    import httpx2

    model, meter = runner.live_model({"ANTHROPIC_API_KEY": "test-key"}, 1.0)
    http = anthropic.DefaultAsyncHttpxClient(transport=httpx2.MockTransport(handler))
    metered = model.provider.client
    metered.inner = metered.inner.with_options(http_client=http)
    return model, meter, httpx2


async def test_live_wiring_reads_usage_and_retries():
    bodies = []

    def handler(request):
        bodies.append(json.loads(request.content))
        if len(bodies) == 1:
            return httpx2.Response(529, json={"type": "error", "error": {"type": "overloaded_error", "message": "x"}},
                                   headers={"retry-after-ms": "1"})
        return httpx2.Response(200, json={
            "id": "msg_1", "type": "message", "role": "assistant", "model": MODEL, "stop_reason": "end_turn",
            "stop_sequence": None, "usage": {"input_tokens": 500, "output_tokens": 40},
            "content": [{"type": "text", "text": '{"supported": true, "note": "ok"}'}],
        })

    model, meter, httpx2 = sdk_model(handler)
    verdict = await model.recheck("claim", sections()["KB-307/Duplicate events"])
    assert verdict.supported and len(bodies) == 2
    assert bodies[1]["output_config"]["format"]["schema"]["additionalProperties"] is False
    assert meter.spent == pytest.approx(500 * 0.1e-6 + 40 * 0.5e-6)
    assert meter.calls[0]["retries"] == 1 and meter.unreported > 0


async def test_a_refused_key_stops_the_run():
    def handler(_):
        return httpx2.Response(401, json={"type": "error", "error": {"type": "authentication_error", "message": "no"}})

    model, _, httpx2 = sdk_model(handler)
    run = runner.LiveRun(model, TEAM, 1)
    with pytest.raises(runner.Stop) as stop:
        await run.gather([run.recheck(p) for p in PAIRS.values()])
    assert "test-key" not in str(stop.value)


def test_the_key_comes_from_the_environment_or_the_env_file(tmp_path):
    (tmp_path / ".env").write_text("ANTHROPIC_API_KEY=from-file\nJIRA_API_TOKEN=other\n")
    assert runner.settings(tmp_path, {}) == {"ANTHROPIC_API_KEY": "from-file"}
    assert runner.settings(tmp_path, {"ANTHROPIC_API_KEY": "from-env"}) == {"ANTHROPIC_API_KEY": "from-env"}
    with pytest.raises(runner.Stop, match="ANTHROPIC_API_KEY"):
        runner.live_model({}, 1.0)


# --------------------------------------------------------------- published results

@pytest.mark.parametrize("held_out", [False, True])
async def test_published_offline_results_are_current(held_out):
    tickets, pairs = load_tickets(held_out), load_pairs(held_out)
    now = runner.offline(tickets, pairs, await runner.retrieve(tickets), TEAM)
    saved = json.loads((runner.RESULTS / f"offline{'-held-out' if held_out else ''}.json").read_text(encoding="utf-8"))
    assert json.loads(json.dumps(now)) == saved, "Run `python -m evals.run` and update evals/README.md"


def test_section_keys_are_unique():
    assert len(sections()) == sum(len(a.passages) for a in load_articles())
    assert section_key(load_articles()[0], 0) in sections()
