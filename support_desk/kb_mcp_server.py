"""MCP server exposing article search over a folder of Markdown articles.

    python -m support_desk.kb_mcp_server                      # stdio
    python -m support_desk.kb_mcp_server --http --host 0.0.0.0 --port 8765

Tools:
  search_articles(query, limit=5)  -> JSON list of matching passages, best first (an article can appear
                                      more than once); each also carries the full `article`
  get_article(article_id)          -> JSON article, or null when unknown

Both carry each article's `audience` ("public" or "internal"); the support desk
drafts and cites from public articles only.

The folder comes from --folder or the KB_FOLDER environment variable.
"""

from __future__ import annotations

import argparse
import json
import os
import sys

from mcp.server.mcpserver import MCPServer

from support_desk.connectors.kb_folder import FolderKnowledgeBase


def create_server(kb: FolderKnowledgeBase) -> MCPServer:
    server = MCPServer(
        "support-desk-knowledge-base",
        instructions="Search support knowledge base articles and read one article in full.",
    )

    @server.tool()
    async def search_articles(query: str, limit: int = 5) -> str:
        """Search articles. Returns a JSON list of matching passages, best first, each with its whole article.
        An article can appear more than once, with different passages."""
        limit = max(1, min(int(limit), 25))
        hits = await kb.search(query, limit)
        out = []
        for h in hits:
            ps = h.article.passages[h.passage]
            out.append(
                {
                    "article_id": h.article.id,
                    "title": h.article.title,
                    "section": h.article.section,
                    "url": h.article.url,
                    "audience": h.article.audience,
                    "passage": h.passage,
                    "heading": ps.heading,
                    "text": ps.text,
                    "score": h.score,
                    # The whole article, so a client needs no second call to build the hit.
                    "article": h.article.model_dump(mode="json"),
                }
            )
        return json.dumps(out, ensure_ascii=False)

    @server.tool()
    async def get_article(article_id: str) -> str:
        """Return the full article as JSON, or null when the id is unknown."""
        art = await kb.get_article(article_id)
        return "null" if art is None else art.model_dump_json()

    return server


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="python -m support_desk.kb_mcp_server")
    ap.add_argument("--folder", default=os.environ.get("KB_FOLDER", ""))
    ap.add_argument("--http", action="store_true", help="serve streamable HTTP instead of stdio")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    args = ap.parse_args(argv)
    if not args.folder:
        print("Set --folder or KB_FOLDER to a folder of Markdown articles.", file=sys.stderr)
        raise SystemExit(2)
    server = create_server(FolderKnowledgeBase(args.folder))
    if args.http:
        server.run("streamable-http", host=args.host, port=args.port)
    else:
        server.run("stdio")


if __name__ == "__main__":
    main()
