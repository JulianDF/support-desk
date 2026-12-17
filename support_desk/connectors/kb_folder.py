"""Knowledge base over a folder of Markdown articles.

Each file is an article. The title comes from the YAML front matter key `title`
or, failing that, the first `#` heading. The id comes from the front matter key
`id` or the file name stem. Each `##` section is a passage. Ranking is BM25,
written by hand, and a hit is the best passage of an article.
"""

from __future__ import annotations

import math
import re
from pathlib import Path

import yaml

from support_desk.models import Article, Passage, SearchHit

_TOKEN = re.compile(r"[^\W_]+", re.UNICODE)
_K1 = 1.5
_B = 0.75


def tokenize(text: str) -> list[str]:
    return [t.lower() for t in _TOKEN.findall(text)]


def parse_markdown(raw: str, fallback_id: str) -> Article:
    meta: dict = {}
    body = raw.lstrip("﻿")
    if body.startswith("---"):
        m = re.match(r"^---\s*\n(.*?)\n---\s*(?:\n|$)", body, re.DOTALL)
        if m:
            try:
                loaded = yaml.safe_load(m.group(1))
                if isinstance(loaded, dict):
                    meta = loaded
            except yaml.YAMLError:
                meta = {}
            body = body[m.end():]

    title = str(meta["title"]).strip() if meta.get("title") else ""
    passages: list[Passage] = []
    heading: str | None = None
    lines: list[str] = []
    preamble: list[str] = []

    def flush() -> None:
        nonlocal lines
        text = "\n".join(lines).strip()
        if heading is not None and (text or heading):
            passages.append(Passage(heading=heading, text=text))
        lines = []

    in_fence = False
    for line in body.splitlines():
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
        if not in_fence:
            if line.startswith("# ") and not title:
                title = line[2:].strip()
                continue
            if line.startswith("# "):
                continue
            if line.startswith("## "):
                flush()
                heading = line[3:].strip()
                continue
        if heading is None:
            preamble.append(line)
        else:
            lines.append(line)
    flush()
    intro = "\n".join(preamble).strip()
    if intro and not passages:
        passages.append(Passage(heading=title or fallback_id, text=intro))
    elif intro:
        passages.insert(0, Passage(heading="Overview", text=intro))

    return Article(
        id=str(meta.get("id") or fallback_id),
        title=title or fallback_id,
        section=str(meta.get("section") or ""),
        updated=str(meta.get("updated") or ""),
        url=str(meta["url"]) if meta.get("url") else None,
        passages=passages,
    )


class FolderKnowledgeBase:
    name = "folder"

    def __init__(self, folder: str | Path) -> None:
        self.folder = Path(folder)
        self._sig: tuple | None = None
        self._articles: dict[str, Article] = {}
        # (article id, passage index, term frequencies, length)
        self._docs: list[tuple[str, int, dict[str, int], int]] = []
        self._df: dict[str, int] = {}
        self._avg_len = 0.0

    # -- loading -----------------------------------------------------------

    def _files(self) -> list[Path]:
        if not self.folder.is_dir():
            return []
        return sorted(p for p in self.folder.rglob("*.md") if p.is_file())

    def _reload_if_changed(self) -> None:
        files = self._files()
        sig = tuple((str(p), p.stat().st_mtime_ns, p.stat().st_size) for p in files)
        if sig == self._sig:
            return
        articles: dict[str, Article] = {}
        for p in files:
            try:
                article = parse_markdown(p.read_text(encoding="utf-8"), p.stem)
            except (OSError, UnicodeDecodeError):
                continue
            articles[article.id] = article
        docs = []
        df: dict[str, int] = {}
        for art in articles.values():
            for i, ps in enumerate(art.passages):
                toks = tokenize(f"{art.title} {ps.heading} {ps.heading} {ps.text}")
                tf: dict[str, int] = {}
                for t in toks:
                    tf[t] = tf.get(t, 0) + 1
                for t in tf:
                    df[t] = df.get(t, 0) + 1
                docs.append((art.id, i, tf, len(toks)))
        self._articles, self._docs, self._df = articles, docs, df
        self._avg_len = (sum(d[3] for d in docs) / len(docs)) if docs else 0.0
        self._sig = sig

    # -- protocol ----------------------------------------------------------

    async def search(self, query: str, limit: int = 5) -> list[SearchHit]:
        self._reload_if_changed()
        terms = list(dict.fromkeys(tokenize(query)))
        n = len(self._docs)
        if not terms or n == 0 or limit <= 0:
            return []
        best: dict[str, tuple[float, int]] = {}
        for art_id, idx, tf, length in self._docs:
            score = 0.0
            for t in terms:
                f = tf.get(t, 0)
                if not f:
                    continue
                df = self._df.get(t, 0)
                idf = math.log(1 + (n - df + 0.5) / (df + 0.5))
                score += idf * f * (_K1 + 1) / (f + _K1 * (1 - _B + _B * length / (self._avg_len or 1)))
            if score > 0 and (art_id not in best or score > best[art_id][0]):
                best[art_id] = (score, idx)
        ranked = sorted(best.items(), key=lambda kv: (-kv[1][0], kv[0]))[:limit]
        return [
            SearchHit(article=self._articles[a], passage=idx, score=round(score, 6))
            for a, (score, idx) in ranked
        ]

    async def get_article(self, article_id: str) -> Article | None:
        self._reload_if_changed()
        return self._articles.get(article_id)
