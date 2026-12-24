# Offline results, held-out set (20 tickets, 35 claims)

## Retrieval (BM25, tickets the knowledge base covers)

|  | All | English | Other languages |
| --- | --- | --- | --- |
| Right article ranked first | 13/20 (65%, 95% CI 43%-82%) | 8/12 (67%, 95% CI 39%-86%) | 5/8 (62%, 95% CI 31%-86%) |
| Right article among the results | 18/20 (90%, 95% CI 70%-97%) | 12/12 (100%, 95% CI 76%-100%) | 6/8 (75%, 95% CI 41%-93%) |
| Answering section ranked first | 7/20 (35%, 95% CI 18%-57%) | 3/12 (25%, 95% CI 9%-53%) | 4/8 (50%, 95% CI 22%-78%) |
| Answering section reaches the drafting model | 9/20 (45%, 95% CI 26%-66%) | 4/12 (33%, 95% CI 14%-61%) | 5/8 (62%, 95% CI 31%-86%) |

Section not found: HT01 (KB-104/Retrying safely), HT02 (KB-104/When to involve support), HT03 (KB-104/Before you retry), HT04 (KB-218/Reconnect only when needed), HT08 (KB-307/Duplicate events), HT09 (KB-307/Investigating delivery failures), HT10 (KB-112/Send an invitation), HT11 (KB-112/Invitation delivery), HT14 (KB-112/Send an invitation), HT17 (KB-104/Retrying safely), HT19 (KB-405/Download an invoice)

Uncovered tickets for which the search still returned passages: no cases

## Rule-based support check

| Check | **Unsupported claims missed** | Supported claims flagged |
| --- | --- | --- |
| Rules | 16/19 (84%, 95% CI 62%-94%) | 0/16 (0%, 95% CI 0%-19%) |

| Unsupported claims caught | Rules |
| --- | --- |
| negated | 0/9 (0%, 95% CI 0%-30%) |
| wrong number | 3/6 (50%, 95% CI 19%-81%) |
| invented | 0/1 (0%, 95% CI 0%-79%) |
| unrelated | 0/1 (0%, 95% CI 0%-79%) |
| commitment | 0/2 (0%, 95% CI 0%-66%) |

Missed: HN01, HN02, HN03, HN04, HN05, HN06, HN07, HN08, HN09, HW04, HW05, HW06, HI01, HU01, HC01, HC02. Supported but flagged: none.
