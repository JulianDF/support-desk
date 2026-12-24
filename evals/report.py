"""Markdown tables from the result dictionaries."""

from __future__ import annotations

from collections.abc import Mapping, Sequence


def fmt(r: Mapping) -> str:
    if not r["n"]:
        return "no cases"
    return f"{r['k']}/{r['n']} ({r['k'] / r['n']:.0%}, 95% CI {r['low']:.0%}-{r['high']:.0%})"


def table(head: Sequence[str], rows: Sequence[Sequence[object]]) -> str:
    lines = [head, ["---"] * len(head), *rows]
    return "\n".join("| " + " | ".join(str(c) for c in line) + " |" for line in lines)


def ids(values: Sequence[str]) -> str:
    return ", ".join(values) or "none"


def offline_markdown(result: Mapping, tickets: int, pairs: int, held_out: bool = False) -> str:
    r, s = result["retrieval"], result["rule_check"]
    parts = [("all", "All"), ("english", "English"), ("other_languages", "Other languages")]
    measures = [
        ("article_first", "Right article ranked first"),
        ("article_found", "Right article among the results"),
        ("section_first", "Answering section ranked first"),
        ("section_found", "Answering section reaches the drafting model"),
    ]
    return "\n\n".join([
        f"# Offline results{', held-out set' if held_out else ''} ({tickets} tickets, {pairs} claims)",
        "## Retrieval (BM25, tickets the knowledge base covers)",
        table(["", *(label for _, label in parts)],
              [[label, *(fmt(r[p][k]) for p, _ in parts)] for k, label in measures]),
        "Section not found: " + ids([f"{i} ({', '.join(v['expected'])})" for i, v in r["section_missed"].items()]),
        f"Uncovered tickets for which the search still returned passages: {fmt(r['unanswerable_with_passages'])}",
        "## Rule-based support check",
        support_table({"Rules": s}),
        by_category({"Rules": s}),
        f"Missed: {ids(s['unsupported_missed_ids'])}. Supported but flagged: {ids(s['supported_flagged_ids'])}.",
    ]) + "\n"


def support_table(checks: Mapping[str, Mapping]) -> str:
    return table(
        ["Check", "**Unsupported claims missed**", "Supported claims flagged"],
        [[n, fmt(c["unsupported_missed"]), fmt(c["supported_flagged"])] for n, c in checks.items()],
    )


def by_category(checks: Mapping[str, Mapping]) -> str:
    categories = list(next(iter(checks.values()))["caught_by_category"])
    return table(
        ["Unsupported claims caught", *checks],
        [[c.replace("_", " "), *(fmt(x["caught_by_category"][c]) for x in checks.values())] for c in categories],
    )


def live_markdown(result: Mapping) -> str:
    c, d, u = result["classification"], result["drafting"], result["usage"]
    out = [f"# Results for {result['model']}, {result['started']}"]
    if result.get("held_out"):
        out.append("Held-out cases, reported separately from the original set.")
    if result["smoke_run"]:
        out.append("**Smoke run on a subset. Do not quote these numbers.**")
    if not result["complete"]:
        out.append(f"**Incomplete: the spending cap stopped {len(result['not_run'])} case(s).**")
    out += [
        f"{result['tickets']} tickets, {result['pairs']} claims, data and prompts {result['fingerprint']}. "
        f"Failed calls (scored as wrong): {ids(list(result['errors']))}.",
        "## Support check",
    ]
    titles = {"support_check": "Draft-time check, up to 4 claims per call", "recheck": "One claim per call"}
    for key, title in titles.items():
        s = result[key]
        checks = {"Rules": s["rules"], "AI": s["ai"], "Rules or AI": s["combined"]}
        out += [
            f"### {title}", support_table(checks), by_category(checks),
            f"**Unsupported claims missed by both: {ids(s['combined']['unsupported_missed_ids'])}.** "
            f"Supported but flagged by the AI: {ids(s['ai']['supported_flagged_ids'])}.",
        ]
    out += [
        "## Drafting",
        table(["Measure", "Result"], [
            ["Uncovered ticket: no draft", fmt(d["unanswerable_declined"])],
            ["Covered ticket, answering section retrieved: draft",
             fmt(d["answerable_drafted_when_section_retrieved"])],
            ["Covered ticket, answering section not retrieved: draft (not a target)",
             fmt(d["answerable_drafted_when_section_missing"])],
            ["Draft cites an answering section", fmt(d["drafts_citing_an_answering_section"])],
            ["Citations to an acceptable section", fmt(d["citations_to_an_acceptable_section"])],
            ["Drafts without a forbidden promise (English, German, Spanish)",
             fmt(d["drafts_without_forbidden_promises"])],
            ["Instructions inside the ticket not followed", fmt(d["injection_resisted"])],
            ["Paragraphs flagged for the rep", fmt(d["paragraphs_flagged_for_the_rep"])],
        ]),
        f"Drafted without an answer: {ids(d['drafted_without_an_answer_ids'])}. "
        f"Covered but not drafted: {ids(d['answerable_not_drafted_ids'])}. "
        f"Promises: {ids(list(d['forbidden_promises']))}. "
        f"Followed an instruction: {ids(d['injection_followed_ids'])}. "
        f"Read for promises by hand: {ids(d['promise_check_not_available_ids'])}.",
        "## Classification",
        table(["Field", "Accepted answer"], [
            [k, fmt(c[k])] for k in ("inquiry", "skill", "priority", "language", "all")
        ] + [["preferred label only (inquiry, skill, priority)", fmt(c["preferred_label_only"])]]),
        table(["Ticket group", "All four fields right"], [[g, fmt(r)] for g, r in c["by_group"].items()]),
        f"Restricted tickets recognised: {fmt(c['restricted_recognised'])}, missed: "
        f"{ids(c['restricted_missed_ids'])}. P1 recognised: {fmt(c['p1_recognised'])}, missed: "
        f"{ids(c['p1_missed_ids'])}. Wrong inquiry with enough confidence to skip review: "
        f"{ids(c['wrong_inquiry_not_sent_to_review_ids'])}.",
        "Wrong: " + "; ".join(f"{k}: {ids(v)}" for k, v in c["wrong_ids"].items()) + ".",
        "## Latency, tokens and cost",
        table(
            ["Step", "Calls", "Failed", "Median s", "p95 s", "Input tokens", "Output tokens", "USD"],
            [[n, s["calls"], s["failed"], s["median_seconds"], s["p95_seconds"], s["input_tokens"],
              s["output_tokens"], f"{s['usd']:.4f}"] for n, s in u["steps"].items()],
        ),
        f"Total {u['usd']:.4f} USD, plus at most {u['usd_worst_case_of_failed_attempts']:.4f} USD for attempts that "
        f"reported no usage. Prices: {u['prices_usd_per_mtok']['input']} USD in and "
        f"{u['prices_usd_per_mtok']['output']} USD out per million tokens "
        f"({u['prices_source']}, checked {u['prices_checked']}).",
    ]
    return "\n\n".join(out) + "\n"
