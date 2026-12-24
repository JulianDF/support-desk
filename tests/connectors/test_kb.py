import os
import shutil
import sys
import time
from pathlib import Path

import pytest

from support_desk.connectors.errors import ConnectorError
from support_desk.connectors.kb_folder import FolderKnowledgeBase, parse_markdown
from support_desk.connectors.kb_mcp import McpKnowledgeBase
from support_desk.kb_mcp_server import create_server

FIXTURES = Path(__file__).parent.parent / "fixtures" / "kb"


def test_parse_front_matter_and_heading():
    a = parse_markdown((FIXTURES / "reset-api-key.md").read_text(), "reset-api-key")
    assert a.id == "kb-api-keys" and a.title == "Rotate an API key" and a.url.endswith("/api-keys")
    assert [p.heading for p in a.passages] == ["When to rotate", "Steps", "Limits"]
    b = parse_markdown((FIXTURES / "webhook-retries.md").read_text(), "webhook-retries")
    assert b.id == "webhook-retries" and b.title == "Webhook delivery and retries"
    c = parse_markdown((FIXTURES / "invoice-copies.md").read_text(), "invoice-copies")
    assert c.title == "Download an invoice copy"
    assert c.passages[0].heading == "Overview" and "PDF" in c.passages[0].text


async def test_search_ranks_passages():
    kb = FolderKnowledgeBase(FIXTURES)
    hits = await kb.search("how many times are failed webhook deliveries retried")
    assert hits[0].article.id == "webhook-retries"
    assert hits[0].article.passages[hits[0].passage].heading == "Retries"
    assert [h.score for h in hits] == sorted((h.score for h in hits), reverse=True)
    assert len({(h.article.id, h.passage) for h in hits}) == len(hits)
    hits = await kb.search("who can change the billing address", limit=1)
    assert len(hits) == 1 and hits[0].article.id == "invoice-copies"
    assert hits[0].article.passages[hits[0].passage].heading == "Changing the invoice address"


async def test_search_returns_several_passages_of_an_article_within_bounds(tmp_path):
    long = "\n\n".join(f"## Part {i}\n\nThe pelican eats fish." for i in range(6))
    (tmp_path / "long.md").write_text(f"# Pelican handbook\n\n{long}\n")
    (tmp_path / "short.md").write_text("# Birds\n\n## Feeding\n\nA pelican was seen once near the old harbour wall.\n")
    kb = FolderKnowledgeBase(tmp_path)
    hits = await kb.search("pelican")
    assert [(h.article.id, h.passage) for h in hits] == [("long", 0), ("long", 1), ("long", 2), ("short", 0)]
    assert len(await kb.search("pelican", limit=2)) == 2
    over_mcp = await McpKnowledgeBase(server=create_server(kb)).search("pelican")
    assert [(h.article.id, h.passage) for h in over_mcp] == [(h.article.id, h.passage) for h in hits]


async def test_search_nothing_and_get_article():
    kb = FolderKnowledgeBase(FIXTURES)
    assert await kb.search("zzzz qqqq") == []
    assert await kb.search("") == []
    assert (await kb.get_article("kb-api-keys")).title == "Rotate an API key"
    assert await kb.get_article("missing") is None
    assert await FolderKnowledgeBase(FIXTURES / "nope").search("x") == []


async def test_reload_on_change(tmp_path):
    kb = FolderKnowledgeBase(tmp_path)
    assert await kb.search("pelican") == []
    f = tmp_path / "bird.md"
    f.write_text("# Birds\n\n## Pelican\n\nA pelican has a large bill.\n")
    assert (await kb.search("pelican"))[0].article.id == "bird"
    f.write_text("# Birds\n\n## Heron\n\nA heron stands in water.\n")
    os.utime(f, (time.time() + 5, time.time() + 5))
    assert await kb.search("pelican") == []
    assert (await kb.search("heron"))[0].article.passages[0].heading == "Heron"


async def test_mcp_in_process_round_trip():
    server = create_server(FolderKnowledgeBase(FIXTURES))
    mcp_kb = McpKnowledgeBase(server=server)
    direct = await FolderKnowledgeBase(FIXTURES).search("rotate api key every 90 days")
    hits = await mcp_kb.search("rotate api key every 90 days")
    assert [(h.article.id, h.passage) for h in hits] == [(h.article.id, h.passage) for h in direct]
    assert hits[0].article.passages[hits[0].passage].text.startswith("Rotate a key")
    art = await mcp_kb.get_article("webhook-retries")
    assert art.title == "Webhook delivery and retries" and len(art.passages) == 3
    assert await mcp_kb.get_article("missing") is None


async def test_mcp_stdio_subprocess(tmp_path):
    folder = tmp_path / "kb"
    shutil.copytree(FIXTURES, folder)
    cmd = f"{sys.executable} -m support_desk.kb_mcp_server --folder {folder}"
    kb = McpKnowledgeBase(command=cmd)
    hits = await kb.search("signature header constant time")
    assert hits[0].article.id == "webhook-retries"
    assert (await kb.get_article("kb-api-keys")) is not None


async def test_mcp_failure_is_connector_error():
    kb = McpKnowledgeBase(command=f"{sys.executable} -c 'import sys; sys.exit(1)'")
    with pytest.raises(ConnectorError):
        await kb.search("x")


def test_mcp_needs_target():
    with pytest.raises(ValueError):
        McpKnowledgeBase()


def test_audience_front_matter(caplog):
    a = parse_markdown("---\naudience: internal\n---\n# T\n\n## S\nx\n", "a")
    assert a.audience == "internal"
    assert parse_markdown("# T\n\n## S\nx\n", "b").audience == "public"
    assert parse_markdown("---\naudience: Public\n---\n# T\n", "c").audience == "public"
    assert parse_markdown("---\naudience: staff-only\n---\n# T\n", "d").audience == "internal"
    assert "unknown audience" in caplog.text


async def test_duplicate_ids_keep_the_first_and_warn(tmp_path, caplog):
    (tmp_path / "a.md").write_text("---\nid: same\n---\n# First\n\n## S\nalpha\n")
    (tmp_path / "b.md").write_text("---\nid: same\n---\n# Second\n\n## S\nbeta\n")
    kb = FolderKnowledgeBase(tmp_path)
    assert (await kb.get_article("same")).title == "First"
    assert "Duplicate article id 'same'" in caplog.text and "a.md" in caplog.text and "b.md" in caplog.text


async def test_mcp_carries_audience(tmp_path):
    (tmp_path / "int.md").write_text("---\naudience: internal\n---\n# Pelican notes\n\n## S\npelican\n")
    mcp_kb = McpKnowledgeBase(server=create_server(FolderKnowledgeBase(tmp_path)))
    hits = await mcp_kb.search("pelican")
    assert hits and hits[0].article.audience == "internal"


async def test_mcp_drops_hit_with_stale_passage_index(monkeypatch):
    class Stale(McpKnowledgeBase):
        async def _call(self, tool, arguments, client=None):
            if tool == "search_articles":
                return [
                    {"article_id": "a", "passage": 5, "heading": "Gone", "text": "Invented"},
                    {"article_id": "a", "passage": 0, "heading": "Other", "text": "Not what index 0 says now"},
                    {"article_id": "a", "passage": 0, "heading": "S", "text": "real"},
                ]
            return {"id": "a", "title": "A", "passages": [{"heading": "S", "text": "real"}]}

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    import support_desk.connectors.kb_mcp as mod
    monkeypatch.setattr(mod, "Client", lambda *a, **k: FakeClient())
    hits = await Stale(url="http://x.test").search("q")
    assert [(h.article.id, h.passage) for h in hits] == [("a", 0)]
    assert len(hits[0].article.passages) == 1  # nothing invented


async def test_mcp_search_uses_one_connection(monkeypatch):
    import support_desk.connectors.kb_mcp as mod

    opened = []
    real = mod.Client

    def counting(*a, **k):
        opened.append(1)
        return real(*a, **k)

    monkeypatch.setattr(mod, "Client", counting)
    mcp_kb = McpKnowledgeBase(server=create_server(FolderKnowledgeBase(FIXTURES)))
    hits = await mcp_kb.search("rotate api key every 90 days webhook retries", limit=5)
    assert len(hits) >= 2
    assert len(opened) == 1
    assert hits[0].article.passages and hits[0].article.audience == "public"


async def test_mcp_search_falls_back_to_get_article_on_one_session(monkeypatch):
    """An older server that returns only passages: articles are fetched over the same connection."""
    import support_desk.connectors.kb_mcp as mod

    opened = []

    class FakeClient:
        async def __aenter__(self):
            opened.append(1)
            return self

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(mod, "Client", lambda *a, **k: FakeClient())

    calls = []

    class Old(McpKnowledgeBase):
        async def _call(self, tool, arguments, client=None):
            calls.append((tool, client is not None))
            if tool == "search_articles":
                return [{"article_id": "a", "passage": 0, "text": "real"}, {"article_id": "b", "passage": 0}]
            return {"id": arguments["article_id"], "title": "T", "passages": [{"heading": "S", "text": "real"}]}

    hits = await Old(url="http://x.test").search("q")
    assert len(hits) == 2 and len(opened) == 1
    assert all(shared for _, shared in calls)


def test_cap_query_keeps_head_and_tail():
    from support_desk.connectors.kb_folder import MAX_QUERY_CHARS, cap_query

    assert cap_query("short") == "short"
    q = "HEAD " + "x " * 500_000 + " TAIL"
    c = cap_query(q)
    assert len(c) <= MAX_QUERY_CHARS + 1 and c.startswith("HEAD") and c.endswith("TAIL")


async def test_search_with_huge_query_is_fast():
    kb = FolderKnowledgeBase(FIXTURES)
    start = time.perf_counter()
    hits = await kb.search("webhook retries " + "filler " * 150_000)
    assert time.perf_counter() - start < 1.0
    assert hits and hits[0].article.id == "webhook-retries"
