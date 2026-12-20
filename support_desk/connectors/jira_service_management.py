"""Jira Service Management Cloud connector.

Inbound: a webhook for new issues (Jira admin webhook, or Automation "Send web
request"). Outbound: assignee, priority and inquiry type on the issue, and a
private (internal) comment on the request. See docs/connectors.md for the
endpoints and the documentation each one was written from.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections.abc import Mapping
from datetime import datetime
from typing import Any
from urllib.parse import quote

import httpx

from support_desk.connectors.errors import ConnectorError
from support_desk.models import IncomingTicket

SIGNATURE_HEADER = "x-hub-signature"      # Jira admin webhooks with a secret (WebSub style)
SHARED_SECRET_HEADER = "x-webhook-secret"  # custom header set in an Automation rule

DEFAULT_PRIORITY_MAP = {"P1": "Highest", "P2": "High", "P3": "Medium", "P4": "Low"}


def parse_priority_map(text: str | None) -> dict[str, str]:
    """Parse "P1=Highest,P2=High" into a dict; empty gives the defaults."""
    if not text:
        return dict(DEFAULT_PRIORITY_MAP)
    out = dict(DEFAULT_PRIORITY_MAP)
    for part in text.split(","):
        if "=" in part:
            k, v = part.split("=", 1)
            if k.strip() and v.strip():
                out[k.strip()] = v.strip()
    return out


def adf_to_text(node: Any) -> str:
    """Plain text from an Atlassian Document Format value (or a plain string)."""
    if node is None:
        return ""
    if isinstance(node, str):
        return node.strip()
    out: list[str] = []

    def walk(n: Any) -> None:
        if isinstance(n, list):
            for c in n:
                walk(c)
            return
        if not isinstance(n, dict):
            return
        t = n.get("type")
        if t == "text":
            out.append(str(n.get("text", "")))
        elif t == "hardBreak":
            out.append("\n")
        elif t in ("mention", "emoji", "inlineCard"):
            attrs = n.get("attrs") or {}
            out.append(str(attrs.get("text") or attrs.get("shortName") or attrs.get("url") or ""))
        walk(n.get("content"))
        if t in ("paragraph", "heading", "listItem", "codeBlock", "blockquote", "rule", "tableRow"):
            out.append("\n")

    walk(node)
    return re.sub(r"\n{3,}", "\n\n", "".join(out)).strip()


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        try:
            return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%f%z")
        except ValueError:
            return None


class JiraServiceManagement:
    name = "jira"
    LABEL_PREFIX = "inquiry-"

    def __init__(
        self,
        base_url: str,
        email: str = "",
        api_token: str = "",
        webhook_secret: str = "",
        inquiry_field: str = "",
        priority_map: Mapping[str, str] | None = None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 20.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._secret = webhook_secret or ""
        self.inquiry_field = inquiry_field or ""
        self._field_kind: str | None = None  # "text", "textarea" or "select", read once from Jira
        self.priority_map = dict(priority_map or DEFAULT_PRIORITY_MAP)
        self._client = httpx.AsyncClient(
            base_url=self.base_url,
            auth=(email, api_token) if (email or api_token) else None,
            headers={"Accept": "application/json"},
            timeout=httpx.Timeout(timeout, connect=10.0),
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    # -- inbound -----------------------------------------------------------

    def verify_webhook(self, headers: Mapping[str, str], body: bytes) -> bool:
        if not self._secret:
            return False
        h = {k.lower(): v for k, v in headers.items()}
        secret = self._secret.encode("utf-8")
        sig = h.get(SIGNATURE_HEADER)
        if sig is not None:
            method, _, digest = sig.strip().partition("=")
            if method.lower() != "sha256" or not digest:
                return False
            expected = hmac.new(secret, body, hashlib.sha256).hexdigest()
            return hmac.compare_digest(expected, digest.strip().lower())
        shared = h.get(SHARED_SECRET_HEADER)
        if shared is not None:
            return hmac.compare_digest(shared.encode("utf-8"), secret)
        return False

    def parse_webhook(self, body: bytes) -> IncomingTicket | None:
        try:
            data = json.loads(body)
        except (ValueError, UnicodeDecodeError):
            return None
        if not isinstance(data, dict):
            return None
        event = data.get("webhookEvent")
        if event is not None and event != "jira:issue_created":
            return None
        issue = data.get("issue")
        if isinstance(issue, dict):
            fields = issue.get("fields") or {}
            key = issue.get("key")
            summary = fields.get("summary")
            description = adf_to_text(fields.get("description"))
            reporter = fields.get("reporter") or fields.get("creator") or {}
            name = reporter.get("displayName") or reporter.get("name") or ""
            email = reporter.get("emailAddress") or ""
            created = _parse_time(fields.get("created"))
        else:
            # Flat body from an Automation rule with custom data.
            key = data.get("key")
            summary = data.get("summary")
            description = adf_to_text(data.get("description"))
            name = data.get("reporter_name") or ""
            email = data.get("reporter_email") or ""
            created = _parse_time(data.get("created"))
        if not key or not summary:
            return None
        return IncomingTicket(
            external_id=str(key),
            subject=str(summary),
            body=description or str(summary),
            customer_name=name or "Unknown customer",
            customer_email=email,
            channel="Jira Service Management",
            created_at=created,
        )

    # -- outbound ----------------------------------------------------------

    async def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        try:
            resp = await self._client.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise ConnectorError(f"request failed: {type(exc).__name__}", system=self.name) from exc
        if resp.status_code >= 400:
            detail = ""
            try:
                j = resp.json()
                msgs = (j.get("errorMessages") or []) + list((j.get("errors") or {}).values())
                detail = "; ".join(str(m) for m in msgs)[:200]
            except (ValueError, AttributeError):
                pass
            raise ConnectorError(detail or "request rejected", status=resp.status_code, system=self.name)
        return resp

    def inquiry_label(self, inquiry: str) -> str:
        return f"{self.LABEL_PREFIX}{_slug(inquiry)}"

    async def _inquiry_field_kind(self) -> str:
        """Look up the configured custom field once (GET /rest/api/3/field) and cache how to write it."""
        if self._field_kind is not None:
            return self._field_kind
        resp = await self._request("GET", "/rest/api/3/field")
        try:
            fields = resp.json()
        except ValueError as exc:
            raise ConnectorError("field list was not JSON", system=self.name) from exc
        match = next((f for f in fields if isinstance(f, dict) and f.get("id") == self.inquiry_field), None)
        if match is None:
            raise ConnectorError(
                f"JIRA_INQUIRY_FIELD {self.inquiry_field!r} was not found among the fields this user can see",
                system=self.name,
            )
        schema = match.get("schema") or {}
        ftype, custom = schema.get("type"), str(schema.get("custom") or "")
        if ftype == "option":
            kind = "select"
        elif ftype == "string" and custom.endswith(":textarea"):
            kind = "textarea"
        elif ftype == "string":
            kind = "text"
        else:
            raise ConnectorError(
                f"JIRA_INQUIRY_FIELD {self.inquiry_field!r} has type {ftype!r}; "
                "only single-line text, paragraph text and single-select fields are supported",
                system=self.name,
            )
        self._field_kind = kind
        return kind

    async def _select_value(self, key: str, inquiry: str) -> dict[str, str]:
        """Check the option exists for this issue (editmeta allowedValues) and return {"value": ...}."""
        resp = await self._request("GET", f"/rest/api/3/issue/{key}/editmeta")
        try:
            meta = (resp.json().get("fields") or {}).get(self.inquiry_field)
        except (ValueError, AttributeError) as exc:
            raise ConnectorError("edit metadata was not JSON", system=self.name) from exc
        if not isinstance(meta, dict):
            raise ConnectorError(
                f"field {self.inquiry_field!r} is not editable on this issue "
                "(check the project's screens and field context)",
                system=self.name,
            )
        options = [
            str(o.get("value")) for o in meta.get("allowedValues") or [] if isinstance(o, dict) and o.get("value")
        ]
        for opt in options:
            if opt.casefold() == inquiry.casefold():
                return {"value": opt}
        raise ConnectorError(
            f"the option {inquiry!r} does not exist in field {self.inquiry_field!r}; add it in Jira "
            f"(existing options: {', '.join(options) or 'none'})",
            system=self.name,
        )

    async def update_ticket(
        self,
        external_id: str,
        *,
        owner_external_id: str | None,
        inquiry: str | None,
        priority: str | None,
    ) -> None:
        """None for the inquiry or the priority leaves that field in Jira untouched."""
        key = quote(external_id, safe="")
        fields: dict[str, Any] = {}
        if priority is not None:
            fields["priority"] = {"name": self.priority_map.get(priority, priority)}
        payload: dict[str, Any] = {"fields": fields}
        if inquiry is None:
            pass
        elif self.inquiry_field:
            kind = await self._inquiry_field_kind()
            if kind == "select":
                fields[self.inquiry_field] = await self._select_value(key, inquiry)
            elif kind == "textarea":
                fields[self.inquiry_field] = {
                    "type": "doc", "version": 1,
                    "content": [{"type": "paragraph", "content": [{"type": "text", "text": inquiry}]}],
                }
            else:
                fields[self.inquiry_field] = inquiry
        else:
            new_label = self.inquiry_label(inquiry)
            current = await self._request("GET", f"/rest/api/3/issue/{key}", params={"fields": "labels"})
            existing = (current.json().get("fields") or {}).get("labels") or []
            ops: list[dict[str, str]] = [
                {"remove": lab} for lab in existing if lab.startswith(self.LABEL_PREFIX) and lab != new_label
            ]
            if new_label not in existing:
                ops.append({"add": new_label})
            if ops:
                payload["update"] = {"labels": ops}
        # Everything is looked up and validated before the first write, so a missing option fails cleanly.
        if owner_external_id:
            await self._request("PUT", f"/rest/api/3/issue/{key}/assignee", json={"accountId": owner_external_id})
        if fields or "update" in payload:
            await self._request("PUT", f"/rest/api/3/issue/{key}", json=payload)

    async def add_private_note(self, external_id: str, text: str) -> str:
        """Create an internal comment (`public: false`). Returns its id, or "" when Jira
        answered with success but without a readable id: the comment exists, so this is
        not a failure (a retry would post it twice)."""
        key = quote(external_id, safe="")
        resp = await self._request(
            "POST", f"/rest/servicedeskapi/request/{key}/comment", json={"body": text, "public": False}
        )
        try:
            return str(resp.json()["id"])
        except (ValueError, KeyError, TypeError):
            return ""

    async def list_notes(self, external_id: str, max_pages: int = 20) -> list[tuple[str, str]]:
        """Internal comments on the request as (id, body), oldest first.

        GET /rest/servicedeskapi/request/{key}/comment with public=false and
        internal=true, paged with start and limit (isLastPage ends the loop).
        """
        key = quote(external_id, safe="")
        out: list[tuple[str, str]] = []
        start, limit = 0, 100
        for _ in range(max_pages):
            resp = await self._request(
                "GET", f"/rest/servicedeskapi/request/{key}/comment",
                params={"public": "false", "internal": "true", "start": start, "limit": limit},
            )
            try:
                page = resp.json()
                values = page.get("values") or []
            except (ValueError, AttributeError) as exc:
                raise ConnectorError("comment list was not JSON", system=self.name) from exc
            for c in values:
                if isinstance(c, dict):
                    body = c.get("body")
                    out.append((str(c.get("id", "")), body if isinstance(body, str) else adf_to_text(body)))
            if page.get("isLastPage", True) or not values:
                break
            start += len(values)
        return out
