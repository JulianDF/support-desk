"""Knowledge base reached over MCP.

Works with any MCP server that offers the tools `search_articles(query, limit)`
and `get_article(article_id)` as described in `support_desk.kb_mcp_server`.
Set `KB_MCP_URL` (streamable HTTP) or `KB_MCP_COMMAND` (stdio, a command line).
A connection is opened per call, which keeps the client stateless.
"""

from __future__ import annotations

import json
import shlex
from typing import Any

from mcp import Client, StdioServerParameters

from support_desk.connectors.errors import ConnectorError
from support_desk.models import Article, Passage, SearchHit


class McpKnowledgeBase:
    name = "mcp"

    def __init__(self, url: str | None = None, command: str | None = None, *, server: Any = None,
                 timeout: float = 30.0) -> None:
        """`server` accepts anything `mcp.Client` accepts (used by tests for in-process servers)."""
        if server is not None:
            self._target = server
        elif url:
            self._target = url
        elif command:
            parts = shlex.split(command)
            if not parts:
                raise ValueError("KB_MCP_COMMAND is empty")
            self._target = StdioServerParameters(command=parts[0], args=parts[1:])
        else:
            raise ValueError("Set KB_MCP_URL or KB_MCP_COMMAND")
        self._timeout = timeout

    async def _call(self, tool: str, arguments: dict[str, Any]) -> Any:
        try:
            async with Client(self._target, read_timeout_seconds=self._timeout) as client:
                result = await client.call_tool(tool, arguments)
        except ConnectorError:
            raise
        except Exception as exc:  # transport, protocol or process errors
            raise ConnectorError(f"MCP call {tool} failed: {type(exc).__name__}", system="mcp") from exc
        text = "".join(getattr(b, "text", "") for b in result.content)
        if result.is_error:
            raise ConnectorError(f"MCP tool {tool} returned an error: {text[:200]}", system="mcp")
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            raise ConnectorError(f"MCP tool {tool} returned invalid JSON", system="mcp") from exc

    async def search(self, query: str, limit: int = 5) -> list[SearchHit]:
        data = await self._call("search_articles", {"query": query, "limit": limit})
        hits: list[SearchHit] = []
        for h in data or []:
            # The search result carries only the matching passage; the full
            # article is fetched so that the passage index is valid for it.
            article = await self.get_article(h["article_id"])
            if article is None:
                continue
            idx = int(h.get("passage", 0))
            if not 0 <= idx < len(article.passages):
                # Article changed between calls: place the returned passage by its heading.
                article.passages.append(Passage(heading=h.get("heading", ""), text=h.get("text", "")))
                idx = len(article.passages) - 1
            hits.append(SearchHit(article=article, passage=idx, score=float(h.get("score", 0.0))))
        return hits

    async def get_article(self, article_id: str) -> Article | None:
        data = await self._call("get_article", {"article_id": article_id})
        if not data:
            return None
        return Article.model_validate(data)
