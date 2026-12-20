"""Knowledge base reached over MCP.

Works with any MCP server that offers the tools `search_articles(query, limit)`
and `get_article(article_id)` as described in `support_desk.kb_mcp_server`.
Set `KB_MCP_URL` (streamable HTTP) or `KB_MCP_COMMAND` (stdio, a command line).
A connection is opened per operation (one for a search, one for `get_article`), which
keeps the client stateless; a search takes one tool call because each hit carries its article.
"""

from __future__ import annotations

import json
import shlex
from typing import Any

from mcp import Client, StdioServerParameters

from support_desk.connectors.errors import ConnectorError
from support_desk.models import Article, SearchHit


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

    async def _call(self, tool: str, arguments: dict[str, Any], client: Client | None = None) -> Any:
        """Call one tool, on `client` when given, else on a connection opened for this call."""
        try:
            if client is not None:
                result = await client.call_tool(tool, arguments)
            else:
                async with Client(self._target, read_timeout_seconds=self._timeout) as own:
                    result = await own.call_tool(tool, arguments)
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
        # One session for the whole search. Servers that return the article with each hit
        # (this project's server does) need a single call; for older servers that return only
        # the matching passage, the articles are fetched over the same session.
        try:
            async with Client(self._target, read_timeout_seconds=self._timeout) as client:
                return await self._search(client, query, limit)
        except ConnectorError:
            raise
        except Exception as exc:
            raise ConnectorError(f"MCP call search_articles failed: {type(exc).__name__}", system="mcp") from exc

    async def _search(self, client: Client, query: str, limit: int) -> list[SearchHit]:
        data = await self._call("search_articles", {"query": query, "limit": limit}, client)
        hits: list[SearchHit] = []
        for h in data or []:
            if isinstance(h.get("article"), dict):
                article = Article.model_validate(h["article"])
            else:
                article = await self._article(h["article_id"], client)
            if article is None:
                continue
            try:
                idx = int(h.get("passage", 0))
            except (TypeError, ValueError):
                continue
            if not 0 <= idx < len(article.passages):
                continue  # the article changed between the two calls: drop the hit rather than guess
            if "text" in h and h.get("text") != article.passages[idx].text:
                continue  # same reason: the index now points at a different section
            hits.append(SearchHit(article=article, passage=idx, score=float(h.get("score", 0.0))))
        return hits

    async def _article(self, article_id: str, client: Client | None = None) -> Article | None:
        data = await self._call("get_article", {"article_id": article_id}, client)
        if not data:
            return None
        return Article.model_validate(data)

    async def get_article(self, article_id: str) -> Article | None:
        return await self._article(article_id)
