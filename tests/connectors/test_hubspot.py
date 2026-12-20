import json

import httpx
import pytest

from support_desk.connectors.errors import ConnectorError
from support_desk.connectors.hubspot import HubSpotCRM


def make(handler):
    return HubSpotCRM("pat-token", "https://api.example.test", "support_tier", transport=httpx.MockTransport(handler))


def happy(request: httpx.Request) -> httpx.Response:
    p = request.url.path
    if p == "/crm/v3/objects/contacts/search":
        flt = json.loads(request.content)["filterGroups"][0]["filters"][0]
        if flt["value"] == "ada@example.com":
            return httpx.Response(200, json={"total": 1, "results": [{"id": "501", "properties": {}}]})
        return httpx.Response(200, json={"total": 0, "results": []})
    if p == "/crm/v4/objects/contacts/501/associations/companies":
        return httpx.Response(200, json={"results": [{"toObjectId": 9001, "associationTypes": []}]})
    if p == "/crm/v3/objects/companies/9001":
        assert request.url.params["properties"] == "name,support_tier"
        props = {"name": "Example Co", "support_tier": "Enterprise"}
        return httpx.Response(200, json={"id": "9001", "properties": props})
    return httpx.Response(404)


async def test_find_account():
    acc = await make(happy).find_account("ada@example.com")
    assert (acc.id, acc.company, acc.tier, acc.source) == ("9001", "Example Co", "Enterprise", "crm")


async def test_sends_bearer_token():
    seen = {}

    def h(request):
        seen["auth"] = request.headers["authorization"]
        return httpx.Response(200, json={"results": []})

    await make(h).find_account("x@example.com")
    assert seen["auth"] == "Bearer pat-token"


async def test_unknown_contact_and_no_company():
    assert await make(happy).find_account("nobody@example.com") is None
    assert await make(happy).find_account("") is None

    def no_company(request):
        if request.url.path.endswith("/search"):
            return httpx.Response(200, json={"results": [{"id": "501"}]})
        return httpx.Response(200, json={"results": []})

    assert await make(no_company).find_account("ada@example.com") is None


async def test_empty_tier_is_none():
    def h(request):
        if request.url.path.endswith("/search"):
            return httpx.Response(200, json={"results": [{"id": "501"}]})
        if "associations" in request.url.path:
            return httpx.Response(200, json={"results": [{"toObjectId": 9001}]})
        return httpx.Response(200, json={"id": "9001", "properties": {"name": "Example Co", "support_tier": None}})

    acc = await make(h).find_account("ada@example.com")
    assert acc.tier is None and acc.company == "Example Co"


async def test_error_status():
    def h(request):
        return httpx.Response(401, json={"message": "Authentication credentials not found"})

    with pytest.raises(ConnectorError) as e:
        await make(h).find_account("ada@example.com")
    assert e.value.status == 401 and "pat-token" not in str(e.value)
