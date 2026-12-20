"""HubSpot CRM connector (read only): contact by email, its company, the tier."""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

import httpx

from support_desk.connectors.errors import ConnectorError
from support_desk.models import Account


class HubSpotCRM:
    name = "hubspot"

    def __init__(
        self,
        access_token: str,
        base_url: str = "https://api.hubapi.com",
        tier_property: str = "",
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 15.0,
    ) -> None:
        self.tier_property = tier_property
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
            timeout=httpx.Timeout(timeout, connect=10.0),
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        try:
            resp = await self._client.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise ConnectorError(f"request failed: {type(exc).__name__}", system=self.name) from exc
        if resp.status_code == 404:
            return {}
        if resp.status_code >= 400:
            msg = ""
            try:
                msg = str(resp.json().get("message", ""))[:200]
            except (ValueError, AttributeError):
                pass
            raise ConnectorError(msg or "request rejected", status=resp.status_code, system=self.name)
        try:
            return resp.json()
        except ValueError as exc:
            raise ConnectorError("invalid JSON in response", status=resp.status_code, system=self.name) from exc

    async def find_account(self, email: str) -> Account | None:
        if not email:
            return None
        search = await self._request(
            "POST",
            "/crm/v3/objects/contacts/search",
            json={
                "filterGroups": [{"filters": [{"propertyName": "email", "operator": "EQ", "value": email}]}],
                "properties": ["email", "firstname", "lastname"],
                "limit": 1,
            },
        )
        results = search.get("results") or []
        if not results:
            return None
        contact_id = str(results[0]["id"])

        assoc = await self._request(
            "GET", f"/crm/v4/objects/contacts/{quote(contact_id, safe='')}/associations/companies"
        )
        companies = assoc.get("results") or []
        if not companies:
            return None
        company_id = str(companies[0].get("toObjectId", ""))
        if not company_id:
            return None

        props = ["name"] + ([self.tier_property] if self.tier_property else [])
        company = await self._request(
            "GET", f"/crm/v3/objects/companies/{quote(company_id, safe='')}", params={"properties": ",".join(props)}
        )
        if not company:
            return None
        p = company.get("properties") or {}
        tier = (p.get(self.tier_property) or "").strip() if self.tier_property else ""
        return Account(id=company_id, company=p.get("name") or None, tier=tier or None, source="crm")
