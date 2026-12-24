# Security policy

## Supported versions

Only the current `main` branch is supported. There are no maintained release branches yet.

## Reporting a vulnerability

Please do not open a public issue for a security problem. Use GitHub's private vulnerability reporting instead:
go to the repository's **Security** tab, choose **Report a vulnerability**, and describe the issue, the affected
version or commit, and steps to reproduce it.

Reports are handled on a best-effort basis. Please give a reasonable time to fix a problem before disclosing it.

## Scope notes

The app is designed to run on a trusted network or behind HTTPS. Real webhooks need a public HTTPS address, and the
`APP_BIND` setting in `docker-compose.yml` defaults to this computer only. Never commit `.env` files or real
credentials; report an accidental exposure through the same channel.

## Security review

On 2026-12-18 the repository's author ran an internal adversarial review, using AI reviewer agents working in parallel, each attacking a different area, and then fixed the findings. It was not an external audit or a penetration test. The table lists what the code does about each threat and the tests that exercise it; the README's "Verification status" says what was run against live systems.

| Threat | Control | Tests |
| --- | --- | --- |
| Prompt injection in ticket text | Ticket text is escaped and marked as untrusted data in the prompt. The model's suggestion never decides alone: the top priority, restricted inquiry types, restricted keywords in the text and unknown languages force a rep review, and a flagged priority is not written to Jira until a rep confirms it. | [tests/test_intake.py](tests/test_intake.py) (a stub model that obeys injected instructions), [tests/ai/test_ai.py](tests/ai/test_ai.py) |
| Prompt injection in knowledge base articles | Passages are escaped and the prompt says to treat them as data. This lowers the risk; the rep reads every draft before it is approved. | [tests/test_citations.py](tests/test_citations.py), [tests/ai/test_ai.py](tests/ai/test_ai.py) |
| Unsupported claims in drafted replies | Each paragraph keeps a snapshot of the cited passage; quotes must be verbatim; a rule-based check (and an AI check when a model is configured) flags amounts, commitments and unsupported wording; editing a cited paragraph requires a recheck; a changed or missing source blocks approval until the rep confirms it. | [tests/test_citations.py](tests/test_citations.py), [tests/test_support_check.py](tests/test_support_check.py), [tests/test_checks_ported.py](tests/test_checks_ported.py) |
| Internal-only articles in customer replies | Articles with `audience: internal` (and any unknown value) are never sent to the model or cited. | [tests/test_citations.py](tests/test_citations.py), [tests/connectors/test_kb.py](tests/connectors/test_kb.py) |
| The model taking actions | The model only returns suggestions. The ticketing connector has one comment method, which always sends `public: false`, and it is called only after a rep approves. | [tests/connectors/test_jira.py](tests/connectors/test_jira.py), [tests/test_service.py](tests/test_service.py) |
| Forged or oversized webhooks | HMAC-SHA256 signature or shared secret, compared in constant time; an empty secret rejects everything; the body is capped at 1 MB while streaming, before verification. | [tests/connectors/test_jira.py](tests/connectors/test_jira.py), [tests/test_webhooks.py](tests/test_webhooks.py), [tests/test_intake.py](tests/test_intake.py) |
| Lost tickets, duplicate notes, lost updates | Events are stored in an inbox before the 202 answer and processed with retries; external ids are unique; saves are versioned and retried on conflict (409 after 3 attempts); the internal note is claimed with a lease, carries an approval reference, and a retry first looks for it in Jira. | [tests/test_intake.py](tests/test_intake.py), [tests/test_concurrency.py](tests/test_concurrency.py), [tests/test_citations.py](tests/test_citations.py), [tests/test_postgres.py](tests/test_postgres.py) |
| Demo login or demo data in live mode | The mode is explicit and a database remembers the mode that created it; live mode refuses a demo database and the reverse, and refuses the default or a missing admin password or a short secret key. | [tests/test_config.py](tests/test_config.py), [tests/test_mode_marker.py](tests/test_mode_marker.py) |
| Login guessing, sessions, browser attacks | Attempts are counted before the password is checked; many failures from one address slow it down; sessions are signed, HttpOnly and expire after 12 hours; logout and password changes end sessions; both login branches cost one scrypt run; every response carries a Content-Security-Policy and related headers. | [tests/test_web_security.py](tests/test_web_security.py), [tests/test_accounts.py](tests/test_accounts.py) |
| Malicious brand-kit uploads | Logos are limited to PNG, JPEG, WebP or SVG up to 512 KB, with the type checked by content; SVG is sanitised (scripts, event attributes, styles, `foreignObject` and external references removed). Admin only. | [tests/test_brand.py](tests/test_brand.py), [tests/test_web_security.py](tests/test_web_security.py) |
| Vulnerable or drifting dependencies | Versions are bounded in `pyproject.toml` and pinned in `requirements.lock`; CI runs `pip-audit` on the lock file. Covered in the code and CI, no dedicated test. | `.github/workflows/tests.yml` |

### Known gaps

- The app runs as a single process: the login limiter, the intake worker and the per-ticket write-back lock are in memory.
- The "trusted account" tier rests on the reporter email, which can be spoofed on an email channel.
- The rule-based support check does not recognise numbers written as words, month names or relative dates, sees a reversed negation only in near-identical wording, and a word list cannot judge meaning. The AI check and the rep are the safeguards there.
- Jira 429 rate-limit responses are not handled specially; failed write-backs are retried in the background.
- Customer text is sent to the model provider you configure without redaction.
