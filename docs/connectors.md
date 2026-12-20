# Connectors

## Verification status

- Run against real systems on 2026-12-18: the Jira Service Management REST connector (assign, priority, inquiry label including replacing an old label, internal request comment) on a Jira Service Management Cloud site; the HubSpot connector (contact search, company association, company read) on a HubSpot account; and the full live-mode pipeline on localhost, with a signed webhook body built from a real issue. The model steps were run against the Anthropic API.
- Those runs came before the hardening changes made later the same day. The changed code paths are covered by automated tests only.
- Not verified: a webhook delivered by Jira itself (it needs a public HTTPS address), the Jira custom-field path for the inquiry type, the Jira comment-list call used before retrying a note, and the MCP client against a hosted third-party MCP server.
- The automated tests run the connectors against local mock transports (`httpx.MockTransport`) and, for MCP, real in-process, stdio and streamable HTTP round trips between the client and the server in this repository.

All outbound HTTP calls go through one `httpx.AsyncClient` per connector. Timeouts are per phase: connect 10 s, and read, write and pool 20 s for Jira and 15 s for HubSpot. The MCP client waits up to 30 s for a read. Failures raise `ConnectorError` (`support_desk/connectors/errors.py`) with the system name, the HTTP status and a short message; reps see only the system and status, and the message goes to the server log. Tokens are never put in messages or logs.

`support_desk/connectors/factory.py` builds connectors from environment variables and returns `None` when a system is not configured.

## Jira Service Management Cloud

Module: `support_desk/connectors/jira_service_management.py`.

### Environment

| Variable | Meaning |
| --- | --- |
| `SUPPORT_DESK_TICKETING=jira` | Selects this connector (also implied when `JIRA_BASE_URL` is set). |
| `JIRA_BASE_URL` | Site URL, for example `https://your-site.atlassian.net`. |
| `JIRA_EMAIL`, `JIRA_API_TOKEN` | Basic auth: email plus an Atlassian API token. |
| `JIRA_WEBHOOK_SECRET` | Secret for webhook verification. Empty means every webhook is rejected. |
| `JIRA_INQUIRY_FIELD` | Optional. A custom field id such as `customfield_10050`. Single-line text fields receive a string, paragraph text fields a one-paragraph Atlassian Document Format value, single-select fields `{"value": "<option>"}`. Empty means a label is used. |
| `JIRA_PRIORITY_MAP` | Optional. Maps desk priorities to Jira priority names, for example `P1=Highest,P2=High`. Defaults: P1 Highest, P2 High, P3 Medium, P4 Low. The names must exist in your Jira site. |

### Endpoints used

- `PUT /rest/api/3/issue/{key}/assignee` with `{"accountId": "..."}`. Success is 204. Used when the owner has an `external_ids.jira` account id in the team file.
- `GET /rest/api/3/issue/{key}?fields=labels` (label mode only), to remove an earlier `inquiry-*` label before adding the new one.
- `GET /rest/api/3/field` (custom field mode only, once per process, result cached). Finds the field by `id` and reads `schema.type` (`option` is a single select, `string` is text) and `schema.custom` (a value ending in `:textarea` is paragraph text, which takes Atlassian Document Format). Any other type, or an id that is not listed, raises a `ConnectorError`.
- `GET /rest/api/3/issue/{key}/editmeta` (single-select only), to read the field's `allowedValues`. The inquiry name is matched to an option ignoring case. When no option matches, or the field is not editable on that issue, a `ConnectorError` names the problem and lists the existing options, and nothing has been written yet (the lookups run before the assignee and field writes).
- `PUT /rest/api/3/issue/{key}` with `{"fields": {"priority": {"name": "High"}}}` plus either `"update": {"labels": [{"add": "inquiry-technical-support"}, {"remove": "..."}]}` (default) or `"fields": {"<JIRA_INQUIRY_FIELD>": ...}` where the value is a string (text), an ADF document (paragraph text) or `{"value": "<option>"}` (single select). Success is 204.
- `POST /rest/servicedeskapi/request/{key}/comment` with `{"body": "<plain text>", "public": false}`. Success is 201 and the response `id` is returned as the note id. `public: false` makes it an internal note. The body is a plain string, not Atlassian Document Format. A success answer without a readable `id` still counts as success (the comment exists, so a retry would post it twice).
- `GET /rest/servicedeskapi/request/{key}/comment?public=false&internal=true&start=...&limit=100`, paged until `isLastPage`. Used only before retrying a note whose earlier attempt failed: the desk looks for the approval reference line that ends every note it writes, and records that note instead of posting a second one.
- Auth on all calls: `Authorization: Basic base64(email:api_token)`.

Label values cannot contain spaces, so "Technical support" becomes `inquiry-technical-support`.

The desk calls `update_ticket` only with the fields that changed since its last successful write. A value the desk holds back until a rep confirms it (the priority of a flagged suggestion, or the inquiry type and priority when no suggestion was available) is passed as `None` and left untouched in Jira.

### Webhook setup (done by the user in Jira)

Option A, Jira admin webhook (Jira settings, System, WebHooks):
1. Create a webhook, URL `https://<your public https address>/webhooks/jira`.
2. Enter a secret (a random string) and put the same value in `JIRA_WEBHOOK_SECRET`. Jira cannot show it again after saving.
3. Tick the event "Issue created" (`jira:issue_created`). Restrict with a JQL filter to your service project, for example `project = SD`.
4. Jira sends the header `X-Hub-Signature: sha256=<hex>`, an HMAC-SHA256 of the raw body keyed with the secret. The desk verifies it in constant time.

Option B, Automation rule (Project settings, Automation) in the service project:
1. Trigger: "Work item created" (called "Issue created" in older Jira versions).
2. Action: "Send web request", method POST, URL `https://<your public https address>/webhooks/jira`.
3. Add a header `X-Webhook-Secret` with the value of `JIRA_WEBHOOK_SECRET`. The desk compares it in constant time.
4. Web request body: either the built-in "Issue data" body (same `issue` structure as option A), or custom data with this shape:
   `{"key": "{{issue.key}}", "summary": "{{issue.summary.jsonEncode}}", "description": "{{issue.description.jsonEncode}}", "reporter_name": "{{issue.reporter.displayName.jsonEncode}}", "reporter_email": "{{issue.reporter.emailAddress.jsonEncode}}"}`

Rules in the code: a body over 1 MB is refused (413) before it is read in full or verified. If `X-Hub-Signature` is present it alone decides (a bad signature is not rescued by a shared secret header); otherwise `X-Webhook-Secret` is checked; otherwise the request is rejected (401). A verified new event is stored in the desk's inbox table before the 202 answer and processed from there; a repeat of a known issue key is answered 202 and ignored, unless its earlier processing failed, in which case it is queued again. Jira must reach the desk over public HTTPS, so for local use you need a tunnel or a reverse proxy.

The parser reads `issue.key`, `fields.summary`, `fields.description` (Atlassian Document Format or plain string, converted to text), `fields.reporter.displayName` and `emailAddress` (empty when privacy settings hide it), and `fields.created`. Events other than `jira:issue_created` are ignored.

### Not confirmed

- The shape of the `jira:issue_created` payload was not seen as an official example. The webhooks page says the `issue` object matches the Get issue response, and its example shows `summary`, `created`, `description`, `labels` and `priority`. That page does not mention `reporter` in the payload. Reading `reporter` rests on the Get issue response shape. The live run used a body built from a real Get issue response, not one delivered by Jira.
- The Automation "Send web request" documentation page could not be fetched (404). That Automation can add custom headers was only seen in secondary Atlassian pages and community posts. The smart values in the custom body above (`{{issue.key}}`, `.jsonEncode` and so on) and the exact name of the "Issue data" body option are from memory and unconfirmed. The shared-secret header name `X-Webhook-Secret` is this project's choice.
- Whether Automation in Jira Cloud sends a `webhookEvent` field in the built-in "Issue data" body was not confirmed. The parser accepts a payload without `webhookEvent` and ignores one with another event.
- Custom field writes (text, paragraph text, single select) were exercised only against a local mock transport. Single-select writes use `{"value": "<option>"}`, the shape the Jira Cloud platform documents for select fields in Edit issue. Option ids (`{"id": "..."}`) are not used. Fields of type `array` (multi-select, checkboxes), cascading selects and others are refused. Options of context-specific fields are read from `editmeta` of the issue being updated, not from the field context endpoints.
- The comment-list call (its `public` and `internal` query parameters and the `values`, `isLastPage` paging fields) was written to the documented request comment endpoint and tested against a local mock only.
- Jira priority names are site specific. `JIRA_PRIORITY_MAP` exists for that reason. Whether the account used has Edit issues and Assign issues permission on the project is up to the user.
- A 429 rate-limit response raises `ConnectorError` like any other error; `Retry-After` is not read. The desk retries failed write-backs in the background and failed notes on request.

## HubSpot CRM

Module: `support_desk/connectors/hubspot.py`. Read only.

### Environment

| Variable | Meaning |
| --- | --- |
| `SUPPORT_DESK_CRM=hubspot` | Selects this connector. Optional: setting `HUBSPOT_ACCESS_TOKEN` is enough. |
| `HUBSPOT_ACCESS_TOKEN` | A service key (Development, Keys, Service Keys), or the access token of a private app on accounts that still have private apps. Needs read scopes for contacts and companies (`crm.objects.contacts.read`, `crm.objects.companies.read`). |
| `HUBSPOT_BASE_URL` | Defaults to `https://api.hubapi.com`. |
| `HUBSPOT_TIER_PROPERTY` | Internal name of a company property that holds the support tier. Empty means no tier is read. |

### Endpoints used

1. `POST /crm/v3/objects/contacts/search` with `{"filterGroups": [{"filters": [{"propertyName": "email", "operator": "EQ", "value": "<email>"}]}], "properties": [...], "limit": 1}`. The response has `results[].id`.
2. `GET /crm/v4/objects/contacts/{contactId}/associations/companies`. The first `results[].toObjectId` is used.
3. `GET /crm/v3/objects/companies/{companyId}?properties=name,<HUBSPOT_TIER_PROPERTY>`. The response has `properties`.
- Auth: `Authorization: Bearer <token>`.

No contact, no associated company, or a 404 gives `None`: the desk uses the team file's default tier and shows the account as not found. Any other failure raises `ConnectorError`; the desk retries the lookup twice during intake and then marks the account "CRM unavailable" and flags the ticket for review. The tier value is matched to the team file's tiers ignoring case; an unknown value gets the default tier and a review flag.

### Not confirmed

- HubSpot's current documentation is organised around date-versioned paths (the pages show `/crm/objects/2026-09/...`) and links the v3 and v4 APIs as the previous version. The paths used here (`/crm/v3/...`, `/crm/v4/...`) are the previous, still documented style. They answered in the live run on 2026-12-18; if they are retired, only the three path strings in `hubspot.py` need to change.
- The v4 per-record association response shape (`results[].toObjectId`) was confirmed from the batch read example in the documentation (`to[].toObjectId`) and from the live run, not from a single-record documentation example.
- Bearer-token authentication was not on the pages fetched. It was checked on 2026-12-18 against a free HubSpot account on the EU data centre: a service key sent as `Authorization: Bearer` to `https://api.hubapi.com` was accepted. That account offered service keys only; private app tokens were not tried.
- Seats, account manager and other account fields are not read; `Account.seats` and `csm` stay empty.
- Pagination (more than one associated company) is not followed; the first company is used.

## Knowledge base, folder

Module: `support_desk/connectors/kb_folder.py`. Environment: `KB_FOLDER`, `KB_BACKEND=folder` (or unset when only `KB_FOLDER` is set).

Every `*.md` file under the folder (recursive) is an article. Title: front matter `title:`, else the first `# ` heading, else the id. Id: front matter `id:`, else the file name without extension. Optional front matter keys: `section`, `updated`, `url`, `audience`. `audience` is `public` (the default) or `internal`; an unknown value is treated as internal and logged. The desk drafts and cites from public articles only. When two files declare the same id, the first file in path order is kept and a warning names both.

Each `## ` section is a passage (text before the first `##` becomes an "Overview" passage). Ranking is BM25 (k1 1.5, b 0.75) over passages with the article title and the heading counted in, one best passage per article. A query longer than 4,000 characters is cut to its first and last 2,000. The folder is rescanned when a file is added or removed or its modification time or size changes. Loading and scoring run in a worker thread, off the event loop. No vendor documentation was needed for this connector.

## Knowledge base, MCP

Server: `support_desk/kb_mcp_server.py`, built with the official `mcp` Python SDK 2.x (`mcp.server.mcpserver.MCPServer`, `mcp.Client`, `mcp.StdioServerParameters`; the API was read from the installed SDK source). `pyproject.toml` bounds the SDK to `>=2.3,<3` because `FastMCP` from SDK 1.x does not exist in 2.x.

```
python -m support_desk.kb_mcp_server --folder ./articles               # stdio
python -m support_desk.kb_mcp_server --folder ./articles --http --host 0.0.0.0 --port 8765
```

`--folder` defaults to `KB_FOLDER`. The HTTP endpoint is `http://<host>:<port>/mcp`. The server has no authentication of its own; bind it to a private interface or put it behind a proxy that authenticates.

Tools, both returning JSON text:
- `search_articles(query: str, limit: int = 5)`: list of `{article_id, title, section, url, audience, passage, heading, text, score, article}`, where `article` is the full article. `limit` is clamped to 1 to 25.
- `get_article(article_id: str)`: the full article (`id`, `title`, `section`, `updated`, `url`, `audience`, `passages[{heading, text}]`) or `null`.

Client: `support_desk/connectors/kb_mcp.py`. Environment: `KB_BACKEND=mcp`, and `KB_MCP_URL` (streamable HTTP) or `KB_MCP_COMMAND` (a command line started as a stdio server). One session is opened per operation: a search, or one `get_article` (with stdio, one server process each). A search against this repository's server is one tool call, because each hit carries its article. For a server that returns hits without the article, the client fetches each article over the same session. A hit whose passage index is out of range, or whose passage text no longer matches the article, is dropped rather than guessed. Any MCP server offering these two tools with the same result shape works.

Not confirmed: behaviour against third-party MCP servers (for example Atlassian's Confluence server), which have different tool names and would need an adapter. The MCP specification pages were not read; behaviour is from the installed SDK and the local round trips in `tests/connectors/test_kb.py`.

## Appendix: documentation read

### Jira Service Management and Jira Cloud platform (2026-12-17; custom fields 2026-12-18)

- Create request comment, `CommentCreateDTO` (`body` string, `public` boolean, "private/internal (false)"), 201 response with `id`: the official OpenAPI document for the Jira Service Management Cloud REST API, https://developer.atlassian.com/cloud/jira/service-desk/swagger.v3.json (the HTML reference page https://developer.atlassian.com/cloud/jira/service-desk/rest/api-group-request/ was truncated when fetched).
- Assign issue (`accountId` body, 204, `null` unassigns, `-1` default assignee), Edit issue (`fields` and `update` with `add` and `remove` operations, 204): the official OpenAPI document https://dac-static.atlassian.com/cloud/jira/platform/swagger-v3.v3.json.
- Get fields (`GET /rest/api/3/field`, returns `id`, `custom`, `schema` with `type` and `custom`), Get edit issue metadata (`GET /rest/api/3/issue/{key}/editmeta`, `fields` with `schema` and `allowedValues`), and the Edit issue note that single-line custom fields (`textfield`) take a string while `textarea` custom fields take Atlassian Document Format: the OpenAPI document above, read on 2026-12-18 (the HTML reference pages were truncated when fetched).
- Basic auth with email and API token: https://developer.atlassian.com/cloud/jira/platform/basic-auth-for-rest-apis/
- Admin webhook secret, `X-Hub-Signature` header in the form `method=signature`, HMAC over the body, constant-time compare, test vector: https://developer.atlassian.com/cloud/jira/platform/webhooks/

### HubSpot (2026-12-17)

- Contact search, request body (`filterGroups`, `filters`, `propertyName`, `operator`, `value`, `properties`, `limit` default 10 and max 200) and response (`total`, `results[].id/properties`, `paging`): https://developers.hubspot.com/docs/api/crm/search
- Company read by id with `properties` query parameter: https://developers.hubspot.com/docs/api/crm/companies (the path `/crm/v3/objects/companies/{companyId}` was confirmed; the response shape was not shown on that page).
- Associations read and response (`from`, `to[].toObjectId`, `associationTypes`): https://developers.hubspot.com/docs/api/crm/associations and https://developers.hubspot.com/docs/reference/api/crm/associations/association-details
