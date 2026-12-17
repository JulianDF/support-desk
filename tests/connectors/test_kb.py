import os
import shutil
import sys
import time
from pathlib import Path

import pytest

from support_desk.connectors.kb_folder import FolderKnowledgeBase, parse_markdown
from support_desk.connectors.kb_mcp import McpKnowledgeBase
from support_desk.connectors.errors import ConnectorError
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


async def test_search_returns_best_passage_per_article():
    kb = FolderKnowledgeBase(FIXTURES)
    hits = await kb.search("how many times are failed webhook deliveries retried")
    assert hits[0].article.id == "webhook-retries"
    assert hits[0].article.passages[hits[0].passage].heading == "Retries"
    assert len({h.article.id for h in hits}) == len(hits)
    hits = await kb.search("who can change the billing address", limit=1)
    assert len(hits) == 1 and hits[0].article.id == "invoice-copies"
    assert hits[0].article.passages[hits[0].passage].heading == "Changing the invoice address"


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
