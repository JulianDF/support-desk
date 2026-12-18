"""Build connectors from environment variables (spec section 8).

Returns None when a system is not configured. Never imports `demo`.
"""

from __future__ import annotations

from collections.abc import Mapping

from support_desk.connectors.base import CRM, KnowledgeBase, TicketingSystem


def build_ticketing(env: Mapping[str, str]) -> TicketingSystem | None:
    kind = (env.get("SUPPORT_DESK_TICKETING") or "").strip().lower()
    if not kind and env.get("JIRA_BASE_URL"):
        kind = "jira"
    if kind == "jira":
        base = env.get("JIRA_BASE_URL", "").strip()
        if not base:
            return None
        from support_desk.connectors.jira_service_management import (
            JiraServiceManagement,
            parse_priority_map,
        )

        return JiraServiceManagement(
            base_url=base,
            email=env.get("JIRA_EMAIL", ""),
            api_token=env.get("JIRA_API_TOKEN", ""),
            webhook_secret=env.get("JIRA_WEBHOOK_SECRET", ""),
            inquiry_field=env.get("JIRA_INQUIRY_FIELD", ""),
            priority_map=parse_priority_map(env.get("JIRA_PRIORITY_MAP")),
        )
    return None


def build_crm(env: Mapping[str, str]) -> CRM | None:
    kind = (env.get("SUPPORT_DESK_CRM") or "").strip().lower()
    token = env.get("HUBSPOT_ACCESS_TOKEN", "")
    if kind == "hubspot" or (not kind and token):
        if not token:
            return None
        from support_desk.connectors.hubspot import HubSpotCRM

        return HubSpotCRM(
            access_token=token,
            base_url=env.get("HUBSPOT_BASE_URL") or "https://api.hubapi.com",
            tier_property=env.get("HUBSPOT_TIER_PROPERTY", ""),
        )
    return None


def build_knowledge_base(env: Mapping[str, str]) -> KnowledgeBase | None:
    backend = (env.get("KB_BACKEND") or "").strip().lower()
    folder = env.get("KB_FOLDER", "").strip()
    if not backend:
        if env.get("KB_MCP_URL") or env.get("KB_MCP_COMMAND"):
            backend = "mcp"
        elif folder:
            backend = "folder"
    if backend == "folder":
        if not folder:
            return None
        from support_desk.connectors.kb_folder import FolderKnowledgeBase

        return FolderKnowledgeBase(folder)
    if backend == "mcp":
        url, cmd = env.get("KB_MCP_URL", "").strip(), env.get("KB_MCP_COMMAND", "").strip()
        if not url and not cmd:
            return None
        from support_desk.connectors.kb_mcp import McpKnowledgeBase

        return McpKnowledgeBase(url=url or None, command=cmd or None)
    return None
