import sys

from support_desk.connectors.factory import build_crm, build_knowledge_base, build_ticketing
from support_desk.connectors.hubspot import HubSpotCRM
from support_desk.connectors.jira_service_management import JiraServiceManagement
from support_desk.connectors.kb_folder import FolderKnowledgeBase
from support_desk.connectors.kb_mcp import McpKnowledgeBase


def test_nothing_configured():
    assert build_ticketing({}) is None
    assert build_crm({}) is None
    assert build_knowledge_base({}) is None


def test_jira():
    t = build_ticketing({"SUPPORT_DESK_TICKETING": "jira", "JIRA_BASE_URL": "https://x.test", "JIRA_EMAIL": "a@x.test",
                         "JIRA_API_TOKEN": "t", "JIRA_WEBHOOK_SECRET": "s", "JIRA_PRIORITY_MAP": "P1=Blocker"})
    assert isinstance(t, JiraServiceManagement)
    assert t.priority_map["P1"] == "Blocker" and t.priority_map["P2"] == "High"
    assert build_ticketing({"SUPPORT_DESK_TICKETING": "jira"}) is None
    assert build_ticketing({"SUPPORT_DESK_TICKETING": "zendesk", "JIRA_BASE_URL": "https://x.test"}) is None


def test_hubspot():
    assert isinstance(build_crm({"SUPPORT_DESK_CRM": "hubspot", "HUBSPOT_ACCESS_TOKEN": "t"}), HubSpotCRM)
    assert build_crm({"SUPPORT_DESK_CRM": "hubspot"}) is None


def test_kb():
    assert isinstance(build_knowledge_base({"KB_BACKEND": "folder", "KB_FOLDER": "/tmp"}), FolderKnowledgeBase)
    assert isinstance(build_knowledge_base({"KB_FOLDER": "/tmp"}), FolderKnowledgeBase)
    assert build_knowledge_base({"KB_BACKEND": "folder"}) is None
    mcp = build_knowledge_base({"KB_BACKEND": "mcp", "KB_MCP_URL": "http://localhost:1/mcp"})
    assert isinstance(mcp, McpKnowledgeBase)
    assert isinstance(build_knowledge_base({"KB_MCP_COMMAND": f"{sys.executable} -V"}), McpKnowledgeBase)
    assert build_knowledge_base({"KB_BACKEND": "mcp"}) is None


def test_factory_does_not_import_demo():
    import ast
    import inspect

    from support_desk.connectors import factory

    for node in ast.walk(ast.parse(inspect.getsource(factory))):
        if isinstance(node, ast.Import):
            assert all(not a.name.startswith("demo") for a in node.names)
        if isinstance(node, ast.ImportFrom):
            assert not (node.module or "").startswith("demo")
