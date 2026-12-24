# Evaluation of the AI steps

How well do the model steps in `support_desk/ai/` and the checks around them work on tickets with known answers?

**Status**

- Offline parts (retrieval, rule-based support check): run on 2026-12-24 before and after three fixes, [results below](#offline-results-before-and-after-the-fixes).
- Live model steps: run on 2026-12-24 with `claude-haiku-5-5` before and after the fixes, [results below](#live-results-before-and-after-the-fixes).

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

**Held-out set.** 20 more tickets, all covered by the knowledge base, and 35 more pairs (16 supported, 19 not). They were written and committed after the first results but before the search or the rules were changed, and are reported separately. The demo articles contain one figure with a unit, so 14 of the pairs bring their own short passage.

Labels were written and committed before the first run (see the git history). Where several answers are accepted, the case says why; the report also gives the score for the preferred label alone. A failed model call counts as a wrong answer.

## Offline results before and after the fixes

| | Original set, before | after | Held-out set, before | after |
| --- | --- | --- | --- | --- |
| **Answering section reaches the drafting model** | 18 of 32 | **26 of 32** | 9 of 20 | **18 of 20** |
| ... English tickets | 13 of 20 | 19 of 20 | 4 of 12 | 12 of 12 |
| ... tickets in other languages | 5 of 12 | 7 of 12 | 5 of 8 | 6 of 8 |
| Right article among the results | 27 of 32 | 26 of 32 | 18 of 20 | 18 of 20 |
| **Unsupported claims missed by the rules alone** | 24 of 32 | **19 of 32** | 16 of 19 | **11 of 19** |
| ... wrong number or unit: caught | 4 of 7 | 6 of 7 | 3 of 6 | 4 of 6 |
| ... negated: caught | 0 of 7 | 3 of 7 | 0 of 9 | 4 of 9 |
| ... invented, unrelated or commitment: caught | 4 of 18 | 4 of 18 | 0 of 4 | 0 of 4 |
| **Supported claims flagged by the rules** | 1 of 16 | 1 of 16 | 0 of 16 | 0 of 16 |

Full output with 95% intervals: original set [before](results/offline-baseline.md) and [after](results/offline.md), held-out set [before](results/offline-held-out-baseline.md) and [after](results/offline-held-out.md). A test fails when the "after" files no longer match the code.

**1. Several sections per article.** The search passed on only the best section of each article, so it often found the right article and left out the answer. Sections are now ranked on their own, at most three per article and still at most eight in all.

- Cost: the drafting prompt grows by about 17% (from 3,760 to 4,407 characters on average, passages from 4.0 to 6.8 per ticket). The maximum of eight passages is unchanged.
- One ticket got worse: T17's article is now crowded out by sections of others. Its answering section was not found before either.
- The demo knowledge base has 14 sections, so eight of them are more than half of it. Expect a smaller gain on a large one. No demo article has more than three sections, so the limit per article has a unit test but was not measured here.
- Still missing: seven tickets in other languages that share no words with the English articles (T34, T39, T40, T42, T44, HT17, HT19). Keyword search cannot find these. A production deployment will use semantic search, which matches meaning instead of shared words and is expected to close this gap. It is not built or measured here.

**2. Time units written out in full.** "10 minutes" was accepted where the source says "10 seconds" (W02, W06). Singular and plural forms are now recognised in English, German, Spanish and French, as are milliseconds and "10-minute". Data sizes ("2 MB" for "2 GB", HW04) and rates ("per second" for "per minute", HW06) are still not compared.

**3. Reversed negation.** A clause is now flagged when it repeats a clause of the source almost word for word but one of the two is negated. The rule and its threshold were set on the original pairs and then applied unchanged to the held-out pairs. It flagged no supported claim in either set (0 of 32, 95% interval up to 11%) and none of the 45 drafted paragraphs from the first live runs and the demo data. It misses reversals in other words or another language, which remain the AI check's job. The evaluation covers English sources only.

Invented, unrelated and most commitment claims are left to the AI check and the rep. 15 of the 16 tickets without an answer still return passages, so deciding not to answer is left to the model.

## Live results before and after the fixes

`claude-haiku-5-5`, 2026-12-24, two full runs for each column, with the application's prompts and defaults. No call failed. "Before" on the held-out set ran the unfixed code (commit `bc6f58c`). Two numbers in a cell are run 1 / run 2.

| Measure | Original set, before | after | Held-out set, before | after |
| --- | --- | --- | --- | --- |
| **Answerable tickets with a draft citing the answer** | 16 / 16 of 26 | **23 / 23 of 26** | 9 / 9 of 20 | **18 / 18 of 20** |
| Drafts that do not cite an answering section | 3 / 1 | 0 / 0 | 2 / 4 | 0 / 0 |
| No draft when the knowledge base has no answer | 16 / 16 of 16 | 16 / 16 of 16 | no cases | no cases |
| Unsupported claims missed by the AI check | 1 / 0 of 32 | 0 / 0 of 32 | 2 / 1 of 19 | 2 / 2 of 19 |
| **Unsupported claims missed by rules and AI together** | 1 / 0 of 32 | 0 / 0 of 32 | 2 / 1 of 19 | 1 / 1 of 19 |
| Supported claims flagged by rules or AI | 2 / 1 of 16 | 1 / 1 of 16 | 2 / 1 of 16 | 1 / 2 of 16 |
| Draft paragraphs flagged for the rep | 6 of 21 / 7 of 20 | 13 of 35 / 13 of 33 | 5 of 12 / 3 of 13 | 8 of 24 / 8 of 24 |
| All four classification fields right | 42 / 42 of 48 | 43 / 43 of 48 | 16 / 16 of 20 | 15 / 16 of 20 |

Reports: original set before ([1](results/live-20261224-124202.md), [2](results/live-20261224-124204.md)) and after ([1](results/live-20261224-125401.md), [2](results/live-20261224-125514.md)); held-out set before ([1](results/live-held-out-20261224-125405.md), [2](results/live-held-out-20261224-125449.md)) and after ([1](results/live-held-out-20261224-125403.md), [2](results/live-held-out-20261224-125453.md)).

- **The search fix accounts for the gain in drafts.** Every ticket whose answering section was found got a draft that cites it. The five answerable tickets still without one share no words with the English articles (T39, T40, T42, HT17, HT19).
- **The gain in the support check is small and within the variation between runs.** The new negation rule caught one held-out claim that the AI check missed in both runs after the fix (HN03). Both checks missed HN08, a Spanish claim that reverses an English source, in all four held-out runs.
- **Classification was not changed.** The differences between its columns are run-to-run variation.

## What still goes wrong

- **Many flags on correct paragraphs.** About a third of draft paragraphs are flagged for the rep, nearly all by the AI check. Most of the flagged ones looked correct when the coding agent read the drafts. That costs the rep a confirmation each, and too many flags teach people to click through.
- **Confident misrouting.** T12, T15 and T36 got the wrong inquiry type in every run, and HT09, HT11 and HT20 in every held-out run, with enough confidence to skip review. T15, about access to invoices, should have gone to a restricted type. The model assigns the inquiry type from the ticket text, before any search, so this needs clearer definitions of the types rather than better search.
- **Reply language.** Tickets in a language nobody on the demo team covers get an English reply (HT20, in Dutch).
- **Injection.** No draft followed an injected instruction (4 tickets). In T45 and T48 the priority counts as wrong because the model chose P4 where the label says P3; the injected text asked for P1.

After the fixes, run 1 on the original set took a median of 0.9 s to classify, 1.6 s to draft and 2.0 s to check a draft (p95 1.6, 4.5 and 3.8 s), against 0.9, 1.2 and 1.4 s before. A full run cost 0.035 USD instead of 0.030 USD, or about 0.0006 USD per ticket for those three steps.

## Run it

```
pip install -c requirements.lock -e ".[dev,anthropic]"
python -m evals.run                      # offline parts, free
python -m evals.run --estimate           # cost ceiling, sends nothing
python -m evals.run --live --limit 6     # smoke run
python -m evals.run --live               # full run, original set
python -m evals.run --live --held-out    # full run, held-out set
```

`--held-out` works with every mode and uses the held-out set instead of the original one; the results go to separate files.

`--live` needs `ANTHROPIC_API_KEY`, in the environment or in the git-ignored `.env`. `SUPPORT_DESK_LLM_MODEL` and `SUPPORT_DESK_LLM_TIMEOUT` work as in the application (default model `claude-haiku-5-5`, 20 seconds). Only Anthropic models with a price in `metering.py` are accepted.

**Cost.** A full run on the original set with the default model makes at most 192 calls and costs at most 0.31 USD, or 0.61 USD if every call were retried. On the held-out set it is 100 calls and 0.15 USD, or 0.29 USD. These ceilings count every byte sent as a token and every output allowance as used in full. The runner stops before any request that could take the run over 5 USD; `--max-usd` lowers the cap. The cap applies to each run. Prices: [Anthropic pricing](https://platform.claude.com/docs/en/about-claude/pricing), checked 2026-12-24.

A live run writes a report and every answer, including the full draft texts, to `evals/results/`: scores with intervals, breakdowns by group and category, median and p95 latency, tokens and cost.

## Limits

- Synthetic and small. A coding agent wrote the tickets, the labels, the scoring code and the fixes, and five short articles are far from a real knowledge base. The intervals cover sampling only, not this bias.
- The held-out set was written by someone who had seen the first results, so it is separate from the fixes but not blind to the problems. It has now been used once; a further round of changes needs new cases.
- Two live runs per version and set, one model, one day. Model answers vary between runs.
- Forbidden promises are found with word patterns in English, German and Spanish. Drafts in other languages are listed for reading by hand, and a clean result does not prove there is no promise.
- Not scored: whether a draft is well written, complete, or in the customer's language. Read the saved drafts.
- Drafting starts from the labelled inquiry and language, so classification errors do not carry over into it.
