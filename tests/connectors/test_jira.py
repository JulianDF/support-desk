import hashlib
import hmac
import json

import httpx
import pytest

from support_desk.connectors.errors import ConnectorError
from support_desk.connectors.jira_service_management import JiraServiceManagement, adf_to_text

SECRET = "s3cret"


class FakeJira:
    """A tiny local Jira: records requests and answers like the documented endpoints."""

    def __init__(self, labels=None, fail_on=None, field_schema=None, options=None):
        self.calls: list[httpx.Request] = []
        self.field_schema = field_schema if field_schema is not None else {"type": "string", "custom": "x:textfield"}
        self.options = options if options is not None else ["Billing", "Technical support"]
        self.labels = labels or []
        self.fail_on = fail_on

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        path = request.url.path
        if self.fail_on and path.endswith(self.fail_on):
            return httpx.Response(403, json={"errorMessages": ["No permission"], "errors": {}})
        if path == "/rest/api/3/field":
            return httpx.Response(200, json=[
                {"id": "summary", "custom": False, "schema": {"type": "string", "system": "summary"}},
                {"id": "customfield_10050", "custom": True, "schema": self.field_schema},
            ])
        if path.endswith("/editmeta"):
            return httpx.Response(200, json={"fields": {"customfield_10050": {
                "allowedValues": [{"id": str(i), "value": v} for i, v in enumerate(self.options)]}}})
        if path.endswith("/assignee") and request.method == "PUT":
            return httpx.Response(204)
        if path.startswith("/rest/api/3/issue/") and request.method == "GET":
            return httpx.Response(200, json={"key": "SD-1", "fields": {"labels": self.labels}})
        if path.startswith("/rest/api/3/issue/") and request.method == "PUT":
            return httpx.Response(204)
        if path.endswith("/comment") and request.method == "POST":
            return httpx.Response(201, json={"id": "1000", "body": "x", "public": False})
        return httpx.Response(404)


def make(fake=None, **kw):
    fake = fake or FakeJira()
    return JiraServiceManagement(
        "https://example.atlassian.net/", "me@example.com", "tok", SECRET, transport=httpx.MockTransport(fake), **kw
    ), fake


ADMIN_PAYLOAD = {
    "timestamp": 1700000000000,
    "webhookEvent": "jira:issue_created",
    "issue": {
        "key": "SD-42",
        "fields": {
            "summary": "Webhook keeps failing",
            "created": "2026-12-17T09:30:00.000+0000",
            "description": {
                "type": "doc", "version": 1,
                "content": [
                    {"type": "paragraph", "content": [{"type": "text", "text": "Our endpoint gets 500s."}]},
                    {"type": "paragraph", "content": [{"type": "text", "text": "Please help."}]},
                ],
            },
            "reporter": {"displayName": "Ada Example", "emailAddress": "ada@example.com"},
        },
    },
}


def test_adf_to_text():
    assert adf_to_text(ADMIN_PAYLOAD["issue"]["fields"]["description"]) == "Our endpoint gets 500s.\nPlease help."
    assert adf_to_text("plain") == "plain"
    assert adf_to_text(None) == ""


def test_parse_admin_webhook():
    j, _ = make()
    t = j.parse_webhook(json.dumps(ADMIN_PAYLOAD).encode())
    assert t.external_id == "SD-42"
    assert t.subject == "Webhook keeps failing"
    assert "500s" in t.body
    assert (t.customer_name, t.customer_email) == ("Ada Example", "ada@example.com")
    assert t.created_at is not None and t.created_at.year == 2026


def test_parse_hidden_email_and_other_events():
    j, _ = make()
    p = json.loads(json.dumps(ADMIN_PAYLOAD))
    del p["issue"]["fields"]["reporter"]["emailAddress"]
    t = j.parse_webhook(json.dumps(p).encode())
    assert t.customer_email == ""
    p["webhookEvent"] = "jira:issue_updated"
    assert j.parse_webhook(json.dumps(p).encode()) is None
    assert j.parse_webhook(b"not json") is None
    assert j.parse_webhook(b"[]") is None


def test_parse_flat_automation_body():
    j, _ = make()
    body = {"key": "SD-7", "summary": "Hi", "description": "Text", "reporter_name": "Bo", "reporter_email": "b@x.test"}
    t = j.parse_webhook(json.dumps(body).encode())
    assert (t.external_id, t.body, t.customer_email) == ("SD-7", "Text", "b@x.test")


def test_verify_hmac():
    j, _ = make()
    body = b'{"a": 1}'
    good = "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
    assert j.verify_webhook({"X-Hub-Signature": good}, body)
    assert not j.verify_webhook({"X-Hub-Signature": good}, b'{"a": 2}')
    assert not j.verify_webhook({"X-Hub-Signature": "sha1=abc"}, body)
    assert not j.verify_webhook({"X-Hub-Signature": "garbage"}, body)


def test_verify_shared_secret_and_rejections():
    j, _ = make()
    assert j.verify_webhook({"x-webhook-secret": SECRET}, b"{}")
    assert not j.verify_webhook({"X-Webhook-Secret": "wrong"}, b"{}")
    assert not j.verify_webhook({}, b"{}")
    # a bad signature is not rescued by a correct shared secret
    assert not j.verify_webhook({"X-Hub-Signature": "sha256=00", "X-Webhook-Secret": SECRET}, b"{}")


def test_empty_secret_rejects_everything():
    j = JiraServiceManagement("https://x.test", webhook_secret="")
    body = b"{}"
    sig = "sha256=" + hmac.new(b"", body, hashlib.sha256).hexdigest()
    assert not j.verify_webhook({"X-Hub-Signature": sig}, body)
    assert not j.verify_webhook({"X-Webhook-Secret": ""}, body)


async def test_update_ticket_label_mode():
    j, fake = make(FakeJira(labels=["inquiry-billing", "vip"]))
    await j.update_ticket("SD-1", owner_external_id="acc-1", inquiry="Technical support", priority="P2")
    get, assign, put = fake.calls
    assert assign.method == "PUT" and assign.url.path == "/rest/api/3/issue/SD-1/assignee"
    assert json.loads(assign.content) == {"accountId": "acc-1"}
    assert get.url.params["fields"] == "labels"
    body = json.loads(put.content)
    assert body["fields"] == {"priority": {"name": "High"}}
    assert body["update"]["labels"] == [{"remove": "inquiry-billing"}, {"add": "inquiry-technical-support"}]
    assert assign.headers["authorization"].startswith("Basic ")


async def test_update_ticket_custom_field_and_no_owner():
    j, fake = make(inquiry_field="customfield_10050")
    await j.update_ticket("SD-1", owner_external_id=None, inquiry="Billing", priority="P1")
    assert [c.url.path for c in fake.calls] == ["/rest/api/3/field", "/rest/api/3/issue/SD-1"]
    body = json.loads(fake.calls[1].content)
    assert body == {"fields": {"priority": {"name": "Highest"}, "customfield_10050": "Billing"}}
    await j.update_ticket("SD-2", owner_external_id=None, inquiry="Billing", priority="P1")
    assert sum(c.url.path == "/rest/api/3/field" for c in fake.calls) == 1  # schema is cached


async def test_custom_select_field_sends_value_object():
    j, fake = make(FakeJira(field_schema={"type": "option", "custom": "x:select"}), inquiry_field="customfield_10050")
    await j.update_ticket("SD-1", owner_external_id="acc-1", inquiry="technical support", priority="P2")
    put = fake.calls[-1]
    assert put.url.path == "/rest/api/3/issue/SD-1"
    assert json.loads(put.content)["fields"]["customfield_10050"] == {"value": "Technical support"}
    assert any(c.url.path.endswith("/editmeta") for c in fake.calls)


async def test_custom_select_missing_option_fails_before_any_write():
    j, fake = make(FakeJira(field_schema={"type": "option"}), inquiry_field="customfield_10050")
    with pytest.raises(ConnectorError) as e:
        await j.update_ticket("SD-1", owner_external_id="acc-1", inquiry="Complaint", priority="P2")
    assert "does not exist" in str(e.value) and "Billing" in str(e.value)
    assert not any(c.method == "PUT" for c in fake.calls)


async def test_custom_textarea_field_sends_adf():
    j, fake = make(FakeJira(field_schema={"type": "string", "custom": "x:textarea"}), inquiry_field="customfield_10050")
    await j.update_ticket("SD-1", owner_external_id=None, inquiry="Billing", priority="P1")
    value = json.loads(fake.calls[-1].content)["fields"]["customfield_10050"]
    assert value["type"] == "doc" and value["content"][0]["content"][0]["text"] == "Billing"


async def test_custom_field_unknown_or_unsupported_type():
    j, _ = make(inquiry_field="customfield_99999")
    with pytest.raises(ConnectorError, match="not found"):
        await j.update_ticket("SD-1", owner_external_id=None, inquiry="Billing", priority="P1")
    j, _ = make(FakeJira(field_schema={"type": "array", "items": "option"}), inquiry_field="customfield_10050")
    with pytest.raises(ConnectorError, match="only single-line"):
        await j.update_ticket("SD-1", owner_external_id=None, inquiry="Billing", priority="P1")


async def test_add_private_note_is_not_public():
    j, fake = make()
    nid = await j.add_private_note("SD-1", "Draft reply")
    assert nid == "1000"
    req = fake.calls[0]
    assert req.url.path == "/rest/servicedeskapi/request/SD-1/comment"
    assert json.loads(req.content) == {"body": "Draft reply", "public": False}


async def test_errors_become_connector_error_without_token():
    j, _ = make(FakeJira(fail_on="/comment"))
    with pytest.raises(ConnectorError) as e:
        await j.add_private_note("SD-1", "x")
    assert e.value.status == 403 and "No permission" in str(e.value) and "tok" not in str(e.value)


async def test_network_error():
    def boom(request):
        raise httpx.ConnectError("down")

    j = JiraServiceManagement("https://x.test", "a", "b", "s", transport=httpx.MockTransport(boom))
    with pytest.raises(ConnectorError) as e:
        await j.add_private_note("SD-1", "x")
    assert e.value.status is None
