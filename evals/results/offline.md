# Offline results (48 tickets, 48 claims)

## Retrieval (BM25, tickets the knowledge base covers)

|  | All | English | Other languages |
| --- | --- | --- | --- |
| Right article ranked first | 25/32 (78%, 95% CI 61%-89%) | 18/20 (90%, 95% CI 70%-97%) | 7/12 (58%, 95% CI 32%-81%) |
| Right article among the results | 26/32 (81%, 95% CI 65%-91%) | 19/20 (95%, 95% CI 76%-99%) | 7/12 (58%, 95% CI 32%-81%) |
| Answering section ranked first | 17/32 (53%, 95% CI 36%-69%) | 12/20 (60%, 95% CI 39%-78%) | 5/12 (42%, 95% CI 19%-68%) |
| Answering section reaches the drafting model | 26/32 (81%, 95% CI 65%-91%) | 19/20 (95%, 95% CI 76%-99%) | 7/12 (58%, 95% CI 32%-81%) |

Section not found: T17 (KB-405/Billing disputes), T34 (KB-405/Billing disputes), T39 (KB-307/Successful delivery), T40 (KB-405/Download an invoice), T42 (KB-112/Send an invitation), T44 (KB-405/Billing disputes)

Uncovered tickets for which the search still returned passages: 15/16 (94%, 95% CI 72%-99%)

## Rule-based support check

| Check | **Unsupported claims missed** | Supported claims flagged |
| --- | --- | --- |
| Rules | 24/32 (75%, 95% CI 58%-87%) | 1/16 (6%, 95% CI 1%-28%) |

| Unsupported claims caught | Rules |
| --- | --- |
| negated | 0/7 (0%, 95% CI 0%-35%) |
| wrong number | 4/7 (57%, 95% CI 25%-84%) |
| invented | 0/6 (0%, 95% CI 0%-39%) |
| unrelated | 1/5 (20%, 95% CI 4%-62%) |
| commitment | 3/7 (43%, 95% CI 16%-75%) |

Missed: N01, N02, N03, N04, N05, N06, N07, W02, W04, W06, I01, I02, I03, I04, I05, I06, U01, U02, U03, U04, C02, C04, C05, C07. Supported but flagged: S14.
