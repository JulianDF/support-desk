# Support Desk

Support Desk assigns incoming Jira tickets to a rep and drafts replies with citations. The rep checks the evidence and approves an internal note before anyone responds to the customer.

[Watch the walkthrough](https://julianfeder.me/work/novaflow-support-desk/) · [Run locally](#how-to-run-it) · [Testing](#verification-status) · [Deployment limits](#limits)

[![Support Desk walkthrough preview](https://julianfeder.me/media/novaflow-walkthrough.jpg)](https://julianfeder.me/work/novaflow-support-desk/)

## Business problem

Support requests arrive on half a dozen channels and sit in a shared queue until someone picks one. The rep tags the ticket by hand, copies the account details across from the CRM, searches an unevenly kept knowledge base or asks colleagues, and escalates to specialists in messages nobody tracks.

## Workflow and integrations

```mermaid
flowchart TD
  A[Jira webhook] --> B[Store ticket and assign owner by rules]
  B --> C[AI suggests inquiry type and urgency<br/>from ticket text and team config]
  B --> D[Look up support tier in HubSpot]
  C --> R[Routing rules re-route if nobody has acted]
  D --> R
  R --> E[Draft reply with citations]
  F[Markdown or MCP knowledge base] --> E
  E --> K[Rule-based and AI support checks]
  K --> G{Rep checks sources}
  G -->|Insufficient evidence| H[Write manually or hand off]
  G -->|Approved| I[Add internal note in Jira]
```

### Key design choice

Routing rules give the ticket an owner even if the model is unavailable. The rep can review a cited passage before approving the reply. Jira receives an internal note, keeping customer communication under the rep’s control.

### Validation and deployment

The documented local run used a signed payload built from a real issue, HubSpot, Anthropic and Jira write-back. Apart from the model steps, the hardening changes made after that run are covered by automated tests only. Direct webhook delivery from Jira still needs verification at a public HTTPS endpoint.

A small [evaluation](evals/README.md) runs the model steps with `claude-haiku-5-5` on synthetic tickets and claims. The first run showed that search was the weak point: it often found the right article but passed on the wrong section. The fix was then measured on 20 held-out tickets written before the change:

| | Before | After |
| --- | --- | --- |
| Held-out tickets with a draft that cites the answer | 9 of 20 | 18 of 20 |
| Original answerable tickets with a draft that cites the answer | 16 of 26 | 23 of 26 |
| No draft when the knowledge base has no answer | 16 of 16 | 16 of 16 |

Two runs gave the same counts each time. Known weak points are tickets in languages the articles are not written in, a few confidently misrouted tickets, and support-check flags on about a third of draft paragraphs. A coding agent wrote the tickets and the labels, so these are not accuracy figures for real customers.

### My role

I made all the product decisions and devised the business logic. The engineering was done with coding agents, and I tested and reviewed the result.

## What it does

A support desk that assigns an owner the moment a ticket arrives, suggests the inquiry, urgency and a cited reply, and has a rep approve every reply. Rules pick the owner, AI cites its sources, a rep approves.

- **An owner at once.** A new ticket is saved with an owner chosen by the routing rules before any model or CRM call. The CRM account and the model's suggestions are then applied as an update, and the rules re-route the ticket if nobody has worked on it yet. The rules use trusted account information (the CRM tier), language, shift (with working days and holidays), and inquiry type or specialist skill. Eligibility is checked before workload; workload is the person's Open tickets plus handoffs waiting for their acceptance. Once rep accounts exist, only staff with an active account are chosen.
- **"Why assigned to me?"** lists the routing reasons.
- **Handoffs.** Changing the category shows a destination preview and allows a reassignment with a handoff note. The original owner stays accountable until the recipient accepts. Changing the plan tier needs a reason, because it changes the response target.
- **Supervisors.** The people listed as `fallback_supervisors` in the team file can reassign a ticket at once, with a mandatory reason (for example when the owner is off sick or has left). This is an explicit exception to handoff-on-acceptance; ordinary handoffs are unchanged.
- **Suggestions, reviewed by people.** A model suggests the inquiry type, skill, priority and language, with a confidence. Some suggestions always need a rep's review, whatever the confidence: the most urgent priority, a restricted inquiry type, a restricted type's keywords in the ticket text when the model chose another type, and a language nobody on the team covers. A flagged priority is not written to the ticketing system until a rep confirms or changes it. Corrections are human actions.
- **Cited drafts.** The model drafts a reply in paragraphs from public knowledge base articles only. Each paragraph cites one section of one article, and a copy of that section is saved with the draft. Every paragraph goes through a rule-based support check and, when a model is configured, an AI support check; a flagged paragraph needs the rep's confirmation. If the AI support check fails or times out, every paragraph is flagged. Editing a cited paragraph requires a new confirmation. A rep can delete a paragraph. If no section supports an answer, there is no draft: the rep writes the reply or hands off to a specialist.
- **Citations are checked, not proven.** These checks catch common errors. They do not guarantee a claim is true or fully supported: the rep who approves is responsible for that.
- **A rep approves every reply.** Approving writes the reply as an internal note on the ticket in the ticketing system, and the rep sends it from there. Nothing is sent to customers automatically. Identity, payment and customer-system actions are never automated.
- **Queues:** my tickets, all tickets, needs attention (for example an owner who left the team file, is marked unavailable or has no account, a supervisor fallback, an owner without the qualification, a missing on-call owner, or a plan tier lowered below the CRM's), and team overview.
- **Activity history** records assignments, handoffs, reassignments, tier and priority changes, edits to paragraphs and the sign-off, manual replies, confirmations and rechecks. The approved record keeps the AI's original wording of each paragraph and who confirmed it.

## How it connects

| System | Connection | What travels |
| --- | --- | --- |
| Ticketing system (Jira Service Management) | Webhook in, REST API out | In: new ticket. Out: owner, inquiry type and priority on the ticket; an internal note with the approved reply and its sources |
| CRM (HubSpot) | REST API, read only | Account details (company and support tier) |
| Knowledge base | Folder of Markdown articles, or MCP | Article search |
| Model provider (Anthropic or OpenAI) | Provider SDK | Classification, cited drafting, support checks |

Connectors sit behind small interfaces in `support_desk/connectors/`, so another ticketing system or CRM can be added as one module. Endpoints, the documentation each was written from, and integration notes are in [docs/connectors.md](docs/connectors.md).

## How to run it

You need Docker with Compose.

### Demo

```
docker compose up
```

Open http://localhost:8000 and log in as `admin` / `admin`. With no `.env` file the app starts in demo mode:

- Simulated ticketing system, CRM, knowledge base and model, all backed by files in `demo/data/`. The demo data and the default brand kit use a fictional company; nothing outside `demo/` and `brand/` refers to it.
- No network calls and no model calls. The simulated model returns authored suggestions and drafts for the sample tickets and a keyword-based result for tickets you simulate.
- The clock is frozen at the sample snapshot, so shifts and deadlines look the same on every run.
- A "Demo mode" badge, "Reset demo" and "Simulate a new ticket" are shown. The `admin` login can switch who it works as, to show both sides of a handoff.
- Approving a reply sends nothing and writes to no external system.

Data is kept in a Postgres container and survives restarts. Stop with `docker compose down`; add `-v` to delete the stored data as well. The port is published on this computer only (`127.0.0.1`); `APP_PORT` changes the port and `APP_BIND` the address.

### Live

1. Copy `.env.example` to `.env`. Set `SUPPORT_DESK_MODE=live`, an admin password, a secret key of at least 32 characters (for example the output of `python -c "import secrets; print(secrets.token_urlsafe(48))"`), the team file, and the systems you use (see "Configuration").
2. Set `POSTGRES_PASSWORD` before the first start. An existing database volume keeps the password it was created with.
3. If you ran the demo in this folder, delete its database first: `docker compose down -v` (this also deletes uploaded brand kits). The database remembers the mode that first used it, and live mode refuses a database the demo has used, so demo tickets and accounts made with the public demo login can never reach live mode. Demo mode likewise refuses a live database, because "Reset demo" deletes every ticket.
4. `docker compose up --build`.

Session cookies are HTTPS-only (Secure) in live mode. To test live mode over plain HTTP, set `SUPPORT_DESK_SECURE_COOKIES=0`. Real webhooks need a public HTTPS address (see "Security notes").

To try the demo while keeping a live installation, use a second copy of the repository in another folder, without a `.env` file. Compose names the volumes after the folder, so the copy gets its own database; start it with `APP_PORT=8001 docker compose up`.

## Configuration

All settings are environment variables. Compose reads them from `.env`; [.env.example](.env.example) lists them with empty values.

The mode must be clear. `SUPPORT_DESK_MODE` is `demo` or `live`; any other value is refused. When it is empty, the app starts as the demo only if no live setting is filled in (admin login, secret key, team file, ticketing or CRM settings, a model provider, a knowledge base setting, or a `DATABASE_URL` other than the Compose default). Otherwise it refuses to start. Setting `POSTGRES_PASSWORD` changes the Compose `DATABASE_URL`, so it also needs an explicit mode. Demo mode refuses to start when an admin user or password is set.

| Variable | Meaning |
| --- | --- |
| `APP_BIND` | Compose only. Host address the app port is published on. Default `127.0.0.1` (this computer only). `0.0.0.0` accepts connections from other machines; put HTTPS in front first. |
| `APP_PORT` | Compose only. Host port, default 8000. |
| `POSTGRES_PASSWORD` | Compose only. Password of the Postgres container. The default is for the local demo only. |
| `SUPPORT_DESK_MODE` | `demo` or `live` (see above). |
| `SUPPORT_DESK_ADMIN_USER` | Live mode login name. Default `admin`. |
| `SUPPORT_DESK_ADMIN_PASSWORD` | Live mode. Required, and must not be `admin`. Changing it ends existing admin sessions. |
| `SUPPORT_DESK_SECRET_KEY` | Live mode. Required, at least 32 characters. Signs session cookies. |
| `SUPPORT_DESK_SECURE_COOKIES` | Empty: Secure cookies in live mode, not in demo mode. `0` turns them off in live mode, for testing over plain HTTP only. `1` turns them on. |
| `SUPPORT_DESK_TRUSTED_PROXIES` | Reverse proxy addresses or networks whose `X-Forwarded-For` and `X-Forwarded-Proto` headers are believed, comma-separated (for example `172.16.0.0/12`). Empty: `127.0.0.1` and `::1`. Must be set behind a reverse proxy that reaches the app from another address, or every user shares the proxy's address for the login limits. `*` is refused. |
| `SUPPORT_DESK_TEAM_FILE` | Live mode. Required. Path to the team and routing file (in Compose, a file under `config/` appears as `/app/config/...`). |
| `SUPPORT_DESK_TICKETING` | `jira`. Also implied when `JIRA_BASE_URL` is set. |
| `JIRA_BASE_URL`, `JIRA_EMAIL`, `JIRA_API_TOKEN` | Site URL, account email and Atlassian API token. |
| `JIRA_WEBHOOK_SECRET` | Secret for webhook verification. Empty means every webhook is rejected. |
| `JIRA_INQUIRY_FIELD` | Optional custom field id for the inquiry type, for example `customfield_10050`: a single-line text, paragraph text or single-select field. Empty: a label is used. |
| `JIRA_PRIORITY_MAP` | Optional map from desk priorities to Jira priority names, for example `P1=Highest,P2=High`. |
| `SUPPORT_DESK_CRM` | `hubspot`. Optional: setting `HUBSPOT_ACCESS_TOKEN` is enough. |
| `HUBSPOT_ACCESS_TOKEN`, `HUBSPOT_BASE_URL`, `HUBSPOT_TIER_PROPERTY` | Access token (a service key, or a private app token on accounts that still have private apps), API base URL (default `https://api.hubapi.com`), and the company property that holds the support tier. |
| `KB_BACKEND` | `folder` or `mcp`. Inferred when only one of the following is set. |
| `KB_FOLDER` | Folder of Markdown articles. |
| `KB_MCP_URL`, `KB_MCP_COMMAND` | A streamable HTTP MCP server URL, or a command that starts an MCP server over stdio. |
| `SUPPORT_DESK_LLM_PROVIDER` | `anthropic` or `openai`. Empty: no model. |
| `SUPPORT_DESK_LLM_MODEL` | Model name. Empty: the provider default in `support_desk/ai/providers.py`. |
| `SUPPORT_DESK_LLM_TIMEOUT` | Seconds per model request, 1 to 300. Default 20. At most one retry. |
| `ANTHROPIC_API_KEY`, `OPENAI_API_KEY` | The key for the chosen provider. |
| `DATABASE_URL` | Set by Compose to the Postgres container. Empty outside Compose: a SQLite file in the data directory. |
| `SUPPORT_DESK_DATA_DIR` | Data directory. Compose sets `/data`, a named volume that holds brand uploads. |
| `SUPPORT_DESK_HOST`, `SUPPORT_DESK_PORT` | Listen address and port inside the container. Compose sets `0.0.0.0` and 8000. |
| `SUPPORT_DESK_BRAND_DIR`, `SUPPORT_DESK_DEFAULT_BRAND_DIR` | Where uploaded and default brand kits live. Defaults are `<data dir>/brand` and `brand/default`. |

Live mode without a model provider still works: tickets are routed with defaults (the first inquiry type, priority P3), flagged for review, and no draft is produced. Only the assignee is written to the ticketing system until a rep confirms the inquiry type and priority. The same applies when a model call fails.

### Team and routing file

Who can own tickets, and the rules around them, are in one YAML file. [config/team.example.yaml](config/team.example.yaml) is a neutral, commented example: timezone, inquiry types and their skills, restricted inquiry types and the qualification they need, optional `restricted_keywords`, escalation rules, the supervisors (`fallback_supervisors`), tiers, priorities, SLA targets in minutes, the review confidence threshold, optional `commitment_words` for the support check, and the staff list (languages, inquiries, skills, qualifications, specialist and on-call flags, shift, optional working `days`, and the person's account id in the ticketing system).

Copy it to `config/team.yaml` (git-ignored), edit it, and set `SUPPORT_DESK_TEAM_FILE=/app/config/team.yaml`. Compose mounts `./config` read-only. The file is read at start-up, so changes need a restart. It is validated then: an unknown inquiry type, an invalid shift (`HH:MM-HH:MM`, 24-hour, the end may be `24:00`) or a malformed calendar stops the app with a message.

Restricted inquiry types (for example billing) are only routed to people holding the qualification, whatever their workload. When nobody is eligible, a supervisor owns the ticket and coordinates coverage: someone on shift first, then someone with an active account, then someone who holds the qualification or inquiry type, then someone who speaks the language, in the order listed (when none is on shift, the last one listed). A supervisor without the qualification cannot approve a reply on a restricted type.

SLA clocks count every minute from arrival to the first approved reply, unless the file has `business_hours`. That is a weekly calendar in the team timezone; a day that is missing or empty is closed, and a day may list several ranges:

```yaml
business_hours:
  mon: ["09:00-18:00"]
  tue: ["09:00-18:00"]
  thu: ["09:00-12:00", "13:00-18:00"]
holidays: ["2026-12-25"]    # optional closed dates
```

With a calendar, only minutes inside it count towards the target, daylight-saving changes are handled by working in local time, and the ticket view also carries `due_at`, the moment the target runs out. A range cannot cross midnight: end the day at 24:00 and start the next at 00:00. With a calendar, shifts follow it too: nobody is on shift on a holiday, and a person without their own `days` works the days that have business hours.

`priority_guidance` is an optional one-line description per priority, for example `P1: Service is down or data is at risk, with no workaround`. It is sent to the model when it suggests a priority. Describe the customer's situation; the account tier is not given to the model.

### Knowledge base

Articles are Markdown files. The title comes from front matter `title:` or the first `# ` heading; each `## ` section is a citable passage. Optional front matter keys: `id`, `section`, `updated`, `url`, and `audience`. `audience: public` (the default) may be used to draft and cite replies. `audience: internal` stays searchable but is never sent to the drafting model or cited; an unknown value is treated as internal. When two files declare the same id, the first file in path order is kept and a warning names both. Ranking is keyword based (BM25), one best passage per article.

Folder: put articles in `./articles` (Compose mounts it at `/articles`) and set `KB_FOLDER=/articles`.

MCP: the same search is available as an MCP server with the tools `search_articles` and `get_article`; both return each article's `audience`. Start it with the Compose profile:

```
docker compose --profile kb-mcp up
```

and set in `.env`:

```
KB_BACKEND=mcp
KB_MCP_URL=http://kb-mcp:8765/mcp
```

The server has no authentication of its own. Do not publish its port; Compose does not. Any MCP server offering the same two tools with the same result shape can be used instead. Servers with other tool names would need an adapter.

### Jira Service Management

1. Create an Atlassian API token for an account that may edit and assign issues in your service project. Set `SUPPORT_DESK_TICKETING=jira`, `JIRA_BASE_URL`, `JIRA_EMAIL` and `JIRA_API_TOKEN`.
2. In the team file, set `external_ids: {jira: "<account id>"}` for each person, so owners can be assigned in Jira. Without one, the assignee in Jira is not updated and the ticket shows a warning.
3. Check that the priority names in your Jira site match, or set `JIRA_PRIORITY_MAP`. The inquiry type is written as a label such as `inquiry-technical-support`, or into the custom field named in `JIRA_INQUIRY_FIELD`. The field type is read from Jira once: a single-line or paragraph text field gets the inquiry name, and a single-select field gets that option, which must already exist in the field (otherwise the update stops with a message listing the options, before anything is written).
4. Create a secret (a random string) and set `JIRA_WEBHOOK_SECRET`.
5. Make the app reachable over public HTTPS (see "Security notes"), then in Jira either:
   - Option A: Jira settings, System, WebHooks. URL `https://<your address>/webhooks/jira`, the same secret, event "Issue created", optionally a JQL filter such as `project = SD`. Jira signs the body with `X-Hub-Signature`.
   - Option B: Project settings, Automation. Trigger "Work item created" (older Jira: "Issue created"), action "Send web request", method POST, URL `https://<your address>/webhooks/jira`, header `X-Webhook-Secret` with the secret, and the issue data as the body.

Only fields that changed since the last successful write are sent, so a field a person changed in Jira is left alone unless the app changes it too. Write-backs for one ticket run one at a time. A failed write-back is shown on the ticket and retried in the background (5 attempts with growing pauses) and again at the next start.

When a rep approves a reply, the app writes it to the ticket as an internal note (a request comment with `public: false`). The note ends with an approval reference line. If the call fails, the approval is kept, the rep sees the error category (details go to the server log), and the note can be retried. Before writing again, the app lists the request's internal comments and looks for that reference, so a note created by an attempt whose answer was lost is not posted twice. A write in progress blocks a second one.

### CRM

Set `SUPPORT_DESK_CRM=hubspot` and `HUBSPOT_ACCESS_TOKEN` (a service key, or a private app token on older accounts, with read access to contacts and companies). The app finds the contact by the ticket's email, reads its first associated company, and takes the support tier from the company property named in `HUBSPOT_TIER_PROPERTY`. The tier is matched to the team file's tiers ignoring case; an unknown tier gets `default_tier` and is flagged for review. Without a match the ticket gets `default_tier` and the account is shown as not found. When the CRM cannot be reached, the lookup is retried twice during intake; if it still fails, the ticket shows "CRM unavailable", gets `default_tier` and is flagged for review. The CRM is only read.

### Model provider

Set `SUPPORT_DESK_LLM_PROVIDER` to `anthropic` or `openai`, add that provider's key, and optionally `SUPPORT_DESK_LLM_MODEL` and `SUPPORT_DESK_LLM_TIMEOUT`. The image includes both SDKs. Outputs use the provider's JSON schema mode, with the inquiry types, skills, priorities and languages of the team file as the allowed values; anything outside them is rejected or flagged for review.

**Data sent to the model provider.** Classification sends the ticket subject and text with the team's inquiry types, priorities, priority guidance and languages. Drafting sends the customer's first name, the ticket language and messages, and the public knowledge base passages found by the search. The support checks send drafted paragraphs with their cited sections. Long messages are shortened (their start and end are kept). Nothing is redacted: personal data or secrets that a customer pastes into a ticket are sent to the provider you configure. OpenAI requests are made with `store: false`.

### Branding

The default brand kit is in `brand/default/` (the demo's fictional company). To use your own, log in as the admin and open Settings: set the product and company names, the colours (hex values) and upload a logo. Logos must be PNG, JPEG, WebP or SVG, at most 512 KB; the type is checked by content. SVG files are sanitised: scripts, event attributes, `<style>` elements, `foreignObject` and references outside the file are removed, and style attributes are removed (plain presentation properties such as `fill` are kept as attributes). The uploaded kit is stored in the data volume and replaces the default; Settings can switch back to the default kit.

## Architecture

```mermaid
flowchart TD
    T["Ticketing system<br/>(Jira Service Management)"] -->|"webhook: 1 MB cap, signature check"| IN[("Inbox table<br/>stored before the 202 answer")]
    IN --> W["Intake worker<br/>retries, resumes after a restart"]
    W --> R1["Routing rules assign an owner on defaults<br/>ticket saved"]
    R1 --> S["CRM account and model suggestions<br/>inquiry, priority, language"]
    S --> G["Guard rails flag what a rep must review<br/>rules re-route if nobody has acted"]
    G --> D["Cited draft from public knowledge base sections"]
    D --> C["Checks: verbatim quotes, rule-based support check,<br/>AI support check, source re-check at approval"]
    C --> A["Rep edits, confirms flagged paragraphs, approves"]
    A -->|"internal note"| T
    G -->|"owner; inquiry and priority once confirmed"| T
```

The code is split into pure rules (`support_desk/rules/`: routing, handoff and approval, SLA, the support check), a service layer that composes them with the connectors (`support_desk/service.py`, `support_desk/intake.py`), connectors behind protocols (`support_desk/connectors/`), the model steps (`support_desk/ai/`), and the web layer (`support_desk/web/`).

### Trust boundaries

- **Untrusted:** the webhook body (the signature proves the sender, not the content), ticket text and the reporter's email address, knowledge base text, and model output.
- Ticket text and knowledge base passages are placed in the prompt as delimited data, with angle brackets escaped and an instruction not to follow anything inside them. That reduces prompt injection but does not prevent it, so the guard rails above do not depend on the model behaving.
- Model output is validated: values outside the team file are rejected or replaced by defaults and flagged, citations must point to a section the search returned, and a quote is kept only if it appears word for word in the cited section.
- **Trusted:** the team file, the environment, and the CRM's account data.
- The browser is authenticated by a signed session cookie; state-changing requests are checked for a same-site origin.

### Design decisions

1. **Rules decide the owner; the model suggests.** Routing must be explainable ("Why assigned to me?") and must respect qualifications, languages and shifts before workload. The model's output can be steered by ticket text, so it only supplies the fields the rules route on, and risky suggestions wait for a rep.
2. **A rep approves every reply, and the app never replies to customers.** Approval writes an internal note; the rep sends from the ticketing system. The connector has no call that posts a public comment.
3. **Citations are checked, not proven.** Each paragraph cites one section and keeps a copy of it, so the text a rep confirmed cannot drift. Rule-based and AI checks flag likely problems for a person; they are not a proof of support.
4. **Durable intake.** The verified event is stored before the webhook answers, and the ticket is saved with an owner before any model or CRM call. A model outage, a crash or a bad configuration cannot leave a ticket lost or unowned.
5. **Human changes win.** Intake results are applied without overwriting what a person changed in the meantime, write-backs send only changed fields, and regenerating a draft is an explicit action.
6. **Optimistic concurrency.** Each ticket has a version. A load-change-save that lost a race runs again on the fresh ticket (3 attempts, then HTTP 409), and the state poll never writes ticket documents.
7. **Demo and live are kept apart.** The mode is explicit, the database remembers which mode used it, and the `demo` package is imported only in demo mode.
8. **Supervisor reassignment is a named exception.** Handoffs wait for the recipient, but a ticket whose owner is away must not be stuck, so supervisors can move it at once with a recorded reason.

## Security notes

- Login uses a signed, HttpOnly, SameSite=Lax session cookie, renewed at every login. Sessions end after 12 hours whatever the cookie says. Logging out ends every session of that user, on every browser. Changing the admin password in the environment ends admin sessions; a rep's password change or reset ends that rep's sessions.
- The admin account comes from the environment and is not stored in the database. Each rep has their own account, created by the admin in Settings and linked to one staff member in the team file. A rep always works as that staff member, and every ticket action is recorded under them. A deactivated or deleted account, or one whose staff member left the team file, loses access at its next request.
- Passwords are hashed with scrypt and a per-user salt. Accounts need at least 10 characters, and a rep must choose their own password at first login and after a reset.
- Outside demo mode the admin has no staff identity and cannot change tickets; ticket work needs a rep account. Brand changes and account management are for the admin only.
- Failed logins: at most 5 per user name and address in 5 minutes, counted before the password is checked, so parallel guesses do not get extra tries. After 20 failures from one address, further attempts from it are slowed down (up to 5 seconds each) rather than refused, so junk logins from a shared address cannot lock other users out. The limits are kept in memory.
- Live mode refuses to start if the admin password is unset or `admin`, the secret key is unset or shorter than 32 characters, or the team file is missing.
- Webhooks: the body is limited to 1 MB before it is verified; the signature or shared secret is compared in constant time; an empty `JIRA_WEBHOOK_SECRET` rejects every webhook. `/healthz` returns a bare status; the admin sees intake counts at `/api/health` and failed events in a banner.
- Responses carry a Content-Security-Policy (scripts from the app only, no framing), `X-Content-Type-Options`, `X-Frame-Options`, `Referrer-Policy` and `Permissions-Policy`, plus HSTS when Secure cookies are on. API responses are not cached.
- Reps see an error category for connector and model failures; the details go to the server log. Tokens are never logged.
- Real webhooks need a public HTTPS address. Locally, use a tunnel (any tool that gives your port an HTTPS URL). On a server, put a reverse proxy with a certificate in front of the app, set `APP_BIND` and `SUPPORT_DESK_TRUSTED_PROXIES`. The app itself serves plain HTTP.
- Keep `.env` out of version control. Set `POSTGRES_PASSWORD` on a server, and do not publish the Postgres port.

To report a vulnerability, see [SECURITY.md](SECURITY.md).

## Verification status

| What | How it was verified |
| --- | --- |
| Jira Service Management REST connector: assign, priority, inquiry label (including replacing an old label), internal comment | Run against a real Jira Service Management Cloud site on 2026-12-18 |
| HubSpot connector: contact search, company association, company read | Run against a real HubSpot account (EU data centre, service key) on 2026-12-18 |
| Full live-mode pipeline on localhost: a signed webhook body built from a real issue, HubSpot account, Anthropic model, folder knowledge base, Jira write-back, rep approval to an internal note | Run on 2026-12-18 |
| Model steps (classify, draft, recheck) | Run against the Anthropic API on 2026-12-18 |
| Everything else, including the hardening changes made after those runs | Automated tests only |
| A webhook delivered by Jira itself | Not verified (needs a public HTTPS address) |
| The Jira custom-field path for the inquiry type | Not verified against Jira |
| The OpenAI provider, and its default model name | Not verified |
| The MCP client against a hosted third-party MCP server | Not verified (tested against this repository's server only) |

The automated tests (pytest) cover the rules, the service, the API and web security, and the connectors against local mock transports, with MCP round trips in-process, over stdio and over HTTP. They run on SQLite; the store-level scenarios (optimistic versioning, the inbox, the mode marker, the workload query) also have a PostgreSQL version, run in CI. An adversarial test set feeds injection-style tickets to a stub model that obeys the injection: it tests the guard rails (forced review, held priority), not whether a real model resists prompt injection.

## Limits

- **Single process.** The login limiter, the intake worker and the per-ticket write-back lock live in one process. Run one app process per database.
- **No inbound sync from the ticketing system.** Replies sent and tickets closed in Jira do not flow back, and follow-up messages from the customer are not ingested. Workload therefore drifts until tickets are resolved in the app.
- **"Trusted account" rests on the reporter email.** It can be spoofed on an email channel, and Jira Cloud often hides it under its privacy settings (the ticket then gets the default tier).
- **The rule-based support check has known gaps.** It does not recognise numbers written as words, month names or relative dates, it sees a reversed negation only when the wording is nearly the same as the source, and a word list cannot judge meaning: a section that says "we never refund" contains "refund", so "we will refund you" citing it is not flagged by that rule. The commitment words cover English, German, Spanish and French. The AI support check and the rep are the safeguards there.
- **Keyword search.** The folder knowledge base ranks sections by BM25, without embeddings, and passes up to eight to the model, at most three per article. A ticket that shares no words with the articles, for example in another language, finds nothing. A production deployment will use semantic search to close this gap; it is not built or measured here.
- **No migration tool.** Tables are created at start-up and missing columns are added then.
- **Team file changes need a restart.**
- One admin account, set in the environment. No self-service password reset, single sign-on or two-factor login.
- SLA time is wall-clock unless `business_hours` is set. There is one calendar for the whole team, not one per tier or customer, and no pausing while a ticket waits on the customer.
- Jira Service Management is the only ticketing connector and HubSpot the only CRM (read only; seats and account manager are not read, and only the first associated company is used). Jira custom fields: text and single-select fields work; other types are refused with a message.
- The parser reads the Jira "issue created" payload in the shape of the Get issue response (the reporter email is empty when privacy settings hide it) and accepts an Automation "Send web request" body with or without `webhookEvent`. [docs/connectors.md](docs/connectors.md) describes what the parser accepts.
- Jira 429 rate-limit responses are not handled specially (`Retry-After` is not read); failed write-backs are retried in the background.

## Development

```
python3 -m venv .venv
.venv/bin/pip install -c requirements.lock -e ".[dev,anthropic,openai]"
.venv/bin/python -m pytest -q
```

To run the store-level tests against PostgreSQL as well, point `SUPPORT_DESK_TEST_DATABASE_URL` at a throwaway database (for example `postgresql+psycopg://postgres:postgres@localhost:5432/postgres`). Each test works in its own schema and drops it afterwards. Without the variable, `tests/test_postgres.py` is skipped.

Run the app without Docker (SQLite file in `./data`, demo mode):

```
.venv/bin/python -m support_desk
```

Runtime dependencies have version bounds in `pyproject.toml`, and [requirements.lock](requirements.lock) pins the tested versions; its header explains how to regenerate it. The Docker image uses pinned Python and Postgres images and a regular (non-editable) install from the lock file.

GitHub Actions (`.github/workflows/tests.yml`) runs the tests on Python 3.11 and 3.12, the PostgreSQL tests against a `postgres:16.6` service, `ruff check`, `pip-audit` on the lock file, and a Docker Compose smoke test in demo mode.

## Licence

Free to download, run and modify for noncommercial use. Commercial use needs written permission: ask through [julianfeder.me](https://julianfeder.me). Modify it only in a fork, and credit Julian Feder with a link to this repository. The full terms are in [`LICENSE`](LICENSE). This is a source-available licence, not an open source one.
