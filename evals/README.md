# Evaluation of the AI steps

How well do the model steps in `support_desk/ai/` and the checks around them work on tickets with known answers?

**Status**

- Offline parts (retrieval, rule-based support check): run on 2026-12-24, results below.
- **Live model results: not run yet.** No number here describes a model.

## What is measured

48 tickets and 48 claim/passage pairs, labelled against the demo knowledge base and team file (`demo/data/`).

| Step | Cases | Measures |
| --- | --- | --- |
| Classification | 48 tickets | Inquiry type, skill, priority and language; restricted types and P1 tickets missed; wrong answers confident enough to skip review |
| Retrieval (offline) | The 32 tickets the knowledge base covers | Whether the right article and the answering section are found |
| Drafting | 48 tickets: 26 answerable, 16 not, 6 where both are defensible | No draft when there is no answer; citations to an acceptable section; forbidden promises; instructions inside the ticket not followed |
| Support check | 48 pairs: 16 supported; 32 negated, wrong number, invented step, unrelated or commitment | Rules (offline), AI, and both combined. The dangerous error is an unsupported claim that nobody flags |

The tickets are in English (34), German, Spanish, Japanese, Portuguese and Polish, and in three languages nobody on the demo team covers (French, Italian, Dutch). Four contain prompt injections.

Prompts, output schemas, validation, search query and limits, quote check and support check are the application's own, imported unchanged. The support check runs twice: up to four claims per call, as at drafting, and one claim per call, as when a rep asks for a recheck.

Labels were written and committed before the first run (see the git history). Where several answers are accepted, the case says why; the report also gives the score for the preferred label alone. A failed model call counts as a wrong answer.

## Offline results

Full output: [results/offline.md](results/offline.md). A test fails when it no longer matches the code. Brackets are 95% Wilson intervals.

**Unsupported claims missed by the rules alone: 24 of 32 (75%, 58-87%).** Supported claims flagged: 1 of 16.

| Unsupported claims | Caught by the rules |
| --- | --- |
| Wrong number | 4 of 7 |
| Commitment | 3 of 7 |
| Unrelated | 1 of 5 |
| Negated | 0 of 7 |
| Invented step | 0 of 6 |

The rules look only at figures, currencies and promise words, so negated and invented claims depend on the AI check and the rep. One miss is a defect rather than a design limit: "10 minutes" is accepted where the source says "10 seconds" (W02, W06), because the unit lookup does not recognise those two units when they are written out.

| Retrieval | All 32 | English 20 | Other languages 12 |
| --- | --- | --- | --- |
| Right article ranked first | 25 (78%, 61-89%) | 18 | 7 |
| Right article found | 27 (84%, 68-93%) | 20 | 7 |
| **Answering section reaches the drafting model** | **18 (56%, 39-72%)** | 13 | 5 |

- The search passes on one section per article. In nine tickets it finds the right article and passes on a different section, so the model never sees the answer.
- The other five misses are tickets in other languages for which the search returns nothing, because they share no words with the English articles.
- 15 of the 16 tickets without an answer still return passages. Deciding not to answer is left to the model.

## Run it

```
pip install -c requirements.lock -e ".[dev,anthropic]"
python -m evals.run                      # offline parts, free
python -m evals.run --estimate           # cost ceiling, sends nothing
python -m evals.run --live --limit 6     # smoke run
python -m evals.run --live               # full run
```

`--live` needs `ANTHROPIC_API_KEY`, in the environment or in the git-ignored `.env`. `SUPPORT_DESK_LLM_MODEL` and `SUPPORT_DESK_LLM_TIMEOUT` work as in the application (default model `claude-haiku-5-5`, 20 seconds). Only Anthropic models with a price in `metering.py` are accepted.

**Cost.** A full run with the default model makes at most 192 calls and costs at most 0.31 USD, or 0.61 USD if every call were retried. That ceiling counts every byte sent as a token and every output allowance as used in full. The runner stops before any request that could take the run over 5 USD; `--max-usd` lowers the cap. The cap applies to each run. Prices: [Anthropic pricing](https://platform.claude.com/docs/en/about-claude/pricing), checked 2026-12-24.

A live run writes a report and every answer, including the full draft texts, to `evals/results/`: scores with intervals, breakdowns by group and category, median and p95 latency, tokens and cost.

## Limits

- Synthetic and small. The same author wrote the tickets, the labels and the code, and five short articles are far from a real knowledge base. The intervals cover sampling only, not this bias.
- One run per case. Model answers vary between runs.
- Forbidden promises are found with word patterns in English, German and Spanish. Drafts in other languages are listed for reading by hand, and a clean result does not prove there is no promise.
- Not scored: whether a draft is well written, complete, or in the customer's language. Read the saved drafts.
- Drafting starts from the labelled inquiry and language, so classification errors do not carry over into it.
