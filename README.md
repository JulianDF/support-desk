# Support Desk

AI-assisted routing and replies for support tickets.

## Problem

Support requests arrive on half a dozen channels and sit in a shared queue until someone picks one. The rep tags the ticket by hand, copies the account details across from the CRM, searches an unevenly kept knowledge base or asks colleagues, and escalates to specialists in messages nobody tracks.

## What it does

A support desk that assigns an owner the moment a ticket arrives, suggests the inquiry, urgency and a cited reply, and has a rep approve every reply. Rules pick the owner, AI cites its sources, a rep approves.

- Every new ticket gets an owner at once. Assignment rules use trusted account information, language, shift availability, and inquiry type or specialist skill. Eligibility is checked before workload.
- "Why assigned to me?" lists the routing reasons. Changing the category shows a destination preview and allows a reassignment with a handoff note. The original owner stays accountable until the recipient accepts.
- A model suggests the inquiry type, skill, urgency and language, with a confidence. Correcting a suggestion is a human action. Suggestions below a configurable confidence are flagged for review.
- A model drafts a reply in blocks. Each block cites a numbered passage of a knowledge base article, and the citation links to the exact quote. If a rep edits a cited claim, the block must be rechecked before the reply can be approved. If no passage supports an answer, there is no draft: the rep writes the reply manually or hands off to a specialist.
- Queue views: my tickets, all tickets, needs attention, team overview.
- Nothing is sent to customers automatically. Approving a reply writes the cited draft as an internal note on the ticket in the ticketing system, and the rep sends it from there. Identity, payment and customer-system actions are never automated.

## How it connects

| System | Connection | What travels |
| --- | --- | --- |
| Ticketing system (Jira Service Management) | Webhook in, API out | In: new ticket. Out: owner, inquiry type and urgency on the ticket; an internal note with the cited draft |
| CRM (HubSpot) | API | Account details (company and support tier) |
| Knowledge base | Folder of Markdown articles, or MCP | Article search |

Connectors sit behind small interfaces in `support_desk/connectors/`, so another ticketing system or CRM can be added as one module. Details and the points that could not be confirmed against vendor documentation are in `docs/connectors.md`.

## How to run it

You need Docker with Compose.

```
docker compose up
```

Open http://localhost:8000 and log in as `admin` / `admin`. With no `.env` file the app starts in demo mode (see "Demo mode"). Data is kept in a Postgres container and survives restarts. Stop with `docker compose down`; add `-v` to delete the stored data as well.

To use your own systems, copy `.env.example` to `.env`, fill in what you use, and run `docker compose up --build`. If port 8000 is taken, set `APP_PORT` in `.env`.

## Configuration

All settings are environment variables. Compose reads them from `.env`. `.env.example` lists every variable with an empty value.

| Variable | Meaning |
| --- | --- |
| `APP_PORT` | Compose only. Host port for the app, default 8000. |
| `POSTGRES_PASSWORD` | Compose only. Password of the Postgres container. The default is for local use only; change it on a server. |
| `SUPPORT_DESK_MODE` | `demo` forces demo mode. Any other value runs live. Empty: demo unless `JIRA_BASE_URL` or `JIRA_API_TOKEN` is set. |
| `SUPPORT_DESK_ADMIN_USER` | Live mode login name. Default `admin`. |
| `SUPPORT_DESK_ADMIN_PASSWORD` | Live mode login password. Required, and must not be `admin`. |
| `SUPPORT_DESK_SECRET_KEY` | Live mode. Required. A long random string that signs session cookies. |
| `SUPPORT_DESK_SECURE_COOKIES` | Set to `1` when the app is served over HTTPS. |
| `SUPPORT_DESK_TEAM_FILE` | Live mode. Required. Path to the team and routing file (in Compose, a file under `config/` appears as `/app/config/...`). |
| `SUPPORT_DESK_TICKETING` | `jira`. Also implied when `JIRA_BASE_URL` is set. |
| `JIRA_BASE_URL`, `JIRA_EMAIL`, `JIRA_API_TOKEN` | Site URL, account email and Atlassian API token. |
| `JIRA_WEBHOOK_SECRET` | Secret for webhook verification. Empty means every webhook is rejected. |
| `JIRA_INQUIRY_FIELD` | Optional custom field id for the inquiry type, for example `customfield_10050`. A single-line text, paragraph text or single-select field. Empty: a label is used. |
| `JIRA_PRIORITY_MAP` | Optional map from desk priorities to Jira priority names, for example `P1=Highest,P2=High`. |
| `SUPPORT_DESK_CRM` | `hubspot`. Optional: setting `HUBSPOT_ACCESS_TOKEN` is enough. |
| `HUBSPOT_ACCESS_TOKEN`, `HUBSPOT_BASE_URL`, `HUBSPOT_TIER_PROPERTY` | Access token (a service key, or a private app token on accounts that still have private apps), API base URL (default `https://api.hubapi.com`), and the company property that holds the support tier. |
| `KB_BACKEND` | `folder` or `mcp`. Inferred when only one of the following is set. |
| `KB_FOLDER` | Folder of Markdown articles. |
| `KB_MCP_URL`, `KB_MCP_COMMAND` | A streamable HTTP MCP server URL, or a command that starts an MCP server over stdio. |
| `SUPPORT_DESK_LLM_PROVIDER` | `anthropic` or `openai`. Empty: no model. |
| `SUPPORT_DESK_LLM_MODEL` | Model name. Empty: the provider default. |
| `ANTHROPIC_API_KEY`, `OPENAI_API_KEY` | The key for the chosen provider. |
| `DATABASE_URL` | Set by Compose to the Postgres container. Empty outside Compose: a SQLite file in the data directory. |
| `SUPPORT_DESK_DATA_DIR` | Data directory. Compose sets `/data`, a named volume that holds brand uploads. |
| `SUPPORT_DESK_HOST`, `SUPPORT_DESK_PORT` | Listen address and port inside the container. Compose sets `0.0.0.0` and 8000. |
| `SUPPORT_DESK_BRAND_DIR`, `SUPPORT_DESK_DEFAULT_BRAND_DIR` | Where uploaded and default brand kits live. Defaults are `<data dir>/brand` and `brand/default`. |

Live mode without a model provider still works: tickets are routed with defaults (first inquiry type, priority P3), flagged for review, and no draft is produced.

## Team and routing file

Who can own tickets, and the rules around them, are in one YAML file. `config/team.example.yaml` is a neutral, commented example: timezone, inquiry types and their skills, restricted inquiry types and the qualification they need, escalation rules, fallback supervisors, tiers, priorities, SLA targets in minutes, the review confidence threshold, and the staff list (languages, inquiries, skills, qualifications, specialist and on-call flags, shift, and the person's account id in the ticketing system).

SLA clocks count every minute since arrival unless the file has `business_hours`. That is a weekly calendar in the team timezone; a day that is missing or empty is closed, and a day may list several ranges:

```yaml
business_hours:
  mon: ["09:00-18:00"]
  tue: ["09:00-18:00"]
  thu: ["09:00-12:00", "13:00-18:00"]
holidays: ["2026-12-25"]    # optional closed dates
```

With a calendar, only minutes inside it count towards the target, daylight-saving changes are handled by working in local time, and the ticket view also carries `due_at`, the moment the target runs out. A range cannot cross midnight: end the day at 24:00 and start the next at 00:00. A malformed calendar stops the app at start-up with a message.

`priority_guidance` is an optional one-line description per priority, for example `P1: Service is down or data is at risk, with no workaround`. It is sent to the model when it suggests a priority. Describe the customer's situation; the account tier is not given to the model.

Copy it to `config/team.yaml`, edit it, and set `SUPPORT_DESK_TEAM_FILE=/app/config/team.yaml`. Compose mounts `./config` into the container read-only. Restricted inquiry types (for example billing) are only ever routed to people holding the qualification, whatever their workload.

## Knowledge base

Articles are Markdown files. The title comes from front matter `title:` or the first `# ` heading; each `## ` section is a citable passage. Optional front matter keys: `id`, `section`, `updated`, `url`. Ranking is keyword based (BM25), one best passage per article.

Folder: put articles in `./articles` (Compose mounts it at `/articles`) and set `KB_FOLDER=/articles`.

MCP: the same search is available as an MCP server with the tools `search_articles` and `get_article`. Start it with the Compose profile:

```
docker compose --profile kb-mcp up
```

and set in `.env`:

```
KB_BACKEND=mcp
KB_MCP_URL=http://kb-mcp:8765/mcp
```

The server has no authentication of its own. Do not publish its port; Compose does not. Any MCP server offering the same two tools with the same result shape can be used instead. Servers with other tool names would need an adapter.

## Connecting Jira Service Management

1. Create an Atlassian API token for an account that may edit and assign issues in your service project. Set `SUPPORT_DESK_TICKETING=jira`, `JIRA_BASE_URL`, `JIRA_EMAIL` and `JIRA_API_TOKEN`.
2. In the team file, set `external_ids: {jira: "<account id>"}` for each person, so owners can be assigned in Jira. People without one are not assigned in Jira.
3. Check that the priority names in your Jira site match, or set `JIRA_PRIORITY_MAP`. The inquiry type is written as a label such as `inquiry-technical-support`, or into the custom field named in `JIRA_INQUIRY_FIELD`. The field type is read from Jira once: a single-line or paragraph text field gets the inquiry name, and a single-select field gets that option, which must already exist in the field (otherwise the update stops with a message listing the options, before anything is written).
4. Create a secret (a random string) and set `JIRA_WEBHOOK_SECRET`.
5. Make the app reachable over public HTTPS (see "Security notes"), then in Jira either:
   - Option A: Jira settings, System, WebHooks. URL `https://<your address>/webhooks/jira`, the same secret, event "Issue created", optionally a JQL filter such as `project = SD`. Jira signs the body with `X-Hub-Signature`.
   - Option B: Project settings, Automation. Trigger "Work item created" (older Jira: "Issue created"), action "Send web request", method POST, URL `https://<your address>/webhooks/jira`, header `X-Webhook-Secret` with the secret, and the issue data as the body.

When a rep approves a reply, the app writes it to the ticket as an internal note (a request comment with `public: false`). If that call fails, the approval is kept, the failure is shown and the note can be retried.

## CRM

Set `SUPPORT_DESK_CRM=hubspot` and `HUBSPOT_ACCESS_TOKEN` (a service key, or a private app token on older accounts, with read access to contacts and companies). The app finds the contact by the ticket's email, reads its first associated company, and takes the support tier from the company property named in `HUBSPOT_TIER_PROPERTY`. Without a match the ticket gets the team file's `default_tier` and the account is shown as unknown. The CRM is only read.

## Model provider

Set `SUPPORT_DESK_LLM_PROVIDER` to `anthropic` or `openai`, add that provider's key, and optionally `SUPPORT_DESK_LLM_MODEL`. The image includes both SDKs. Nothing is hard-coded to one provider. Ticket text and knowledge base passages are sent to the provider you choose. Model output is checked: a citation that does not point to a passage the search returned is dropped, and a model verdict on a recheck is advisory; a person confirms.

## Branding

The default brand kit is in `brand/default/` (a fictional company, see "Demo mode"). To use your own, log in and open Settings: set the product and company names, the colours (hex values) and upload a logo. Logos must be PNG, JPEG, WebP or SVG, at most 512 KB; the type is checked by content, and SVG files are sanitised (scripts, event attributes, external references and `foreignObject` are removed). The uploaded kit is stored in the data volume and replaces the default; Settings can switch back to the default kit.

## Demo mode

Demo mode starts when no ticketing credentials are set (or `SUPPORT_DESK_MODE=demo`).

- Simulated ticketing system, CRM, knowledge base and model, all backed by files in `demo/data/`. The demo data and the default brand kit use a fictional company. Nothing outside `demo/` and `brand/` refers to it.
- No network calls and no model calls. The simulated model returns authored suggestions and drafts for the sample tickets and a keyword-based result for tickets you simulate.
- The clock is frozen at the sample snapshot, so shifts and deadlines look the same on every run.
- A "Demo mode" badge, a "Reset demo" action and a "Simulate a new ticket" action are shown.
- Log in as `admin` / `admin`; the login screen shows it. This is accepted only in demo mode.
- Approving a reply in demo mode sends nothing and writes to no external system.

## Security notes

- Login uses a signed session cookie, renewed at every login. The admin account comes from the environment (`SUPPORT_DESK_ADMIN_USER`, `SUPPORT_DESK_ADMIN_PASSWORD`) and is not stored in the database.
- Each rep has their own account, created by the admin in Settings and linked to one staff member in the team file. A rep always works as that staff member, and every ticket action is recorded under them. The admin can reset a password, deactivate, reactivate or delete an account; a deactivated or deleted account, or one whose staff member left the team file, loses access at its next request.
- Passwords are hashed with scrypt and a per-user salt. Accounts need at least 10 characters, and a rep must choose their own password at first login and after a reset.
- Outside demo mode the admin has no staff identity and cannot change tickets; ticket work needs a rep account. Brand changes and account management are for the admin only. In demo mode the `admin` login can switch who it works as ("Working as"), to show both sides of a handoff.
- Failed logins are limited per user name and address, and per address.
- Outside demo mode the app refuses to start if the admin password is unset or `admin`, the secret key is unset, or the team file is missing.
- Webhooks verify a signature or shared secret in constant time and are rejected when `JIRA_WEBHOOK_SECRET` is empty.
- Real webhooks need a public HTTPS address. Locally, use a tunnel (any tool that gives your port 8000 an HTTPS URL). On a server, use a domain with a certificate in front of the app, for example through a reverse proxy, and set `SUPPORT_DESK_SECURE_COOKIES=1`. The app itself serves plain HTTP.
- Keep `.env` out of version control. Change `POSTGRES_PASSWORD` on a server, and do not publish the Postgres port.
- State-changing requests from the browser are checked for a same-site origin.

## Limits

- One admin account, set in the environment. There is no self-service password reset, no single sign-on and no two-factor login.
- SLA time is wall-clock unless `business_hours` is set. There is one calendar for the whole team, not one per tier or customer, and no pausing while a ticket waits on the customer.
- Jira Service Management is the only ticketing connector. Zendesk and others are not built. HubSpot is the only CRM and is read only; seats and account manager are not read, and only the first associated company is used.
- The inquiry type goes to Jira as a label unless a custom field is configured. Text and single-select fields work; multi-select, cascading and other field types are refused with a message.
- The shape of the Jira "issue created" webhook payload (the reporter fields in particular), the Automation "Send web request" body and smart values, the path style of the HubSpot API calls, and behaviour against third-party MCP servers are not confirmed against vendor documentation. `docs/connectors.md` lists each point.
- Jira 429 rate limit responses are not retried.
- Tables are created at start-up; there is no migration tool yet.
- Routing, drafting and approval rules are fixed in code and the team file; the model only suggests.

## Development

```
python3 -m venv .venv
.venv/bin/pip install -e ".[dev,anthropic,openai]"
.venv/bin/python -m pytest -q
```

Run the app without Docker (SQLite file in `./data`, demo mode):

```
.venv/bin/python -m support_desk
```

Tests run in GitHub Actions on Python 3.11 and 3.12 (`.github/workflows/tests.yml`).

## Licence

MIT. See `LICENSE`.
