"""Article-page metadata, for listings that carry no text of their own.

Used by the `sitemap` collector for every new URL, and by `rss` sources with
`excerpt_from_page` when an entry has no summary (DECISIONS.md D-34).

Only what publishers maintain for link previews and search engines is read — Open
Graph and `<meta>` tags, schema.org JSON-LD — plus the paragraphs of the page's
`<article>`. Those survive a redesign; CSS class names do not, so none are relied on.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from html.parser import HTMLParser
from typing import Any

from ba_radar.collectors.base import FetchContext
from ba_radar.normalize import truncate_excerpt

EXCERPT_MAX_CHARS = 2000  # the cap every collector applies (PRD §8)

# Shorter paragraphs inside <article> are labels and bylines ("Engineering",
# "Oct 27, 2026", "Contents"), not text worth handing to the model.
_MIN_PARAGRAPH_WORDS = 6


@dataclass(frozen=True)
class PageMeta:
    title: str = ""
    description: str = ""
    published: datetime | None = None
    body: str = ""

    def excerpt(self, max_chars: int = EXCERPT_MAX_CHARS) -> str:
        """The description, then the opening paragraphs.

        The description is dropped when the page simply opens with it, so the model
        does not read the same sentence twice. Its closing punctuation is ignored for
        that check: a description often ends where the page's first sentence goes on.
        """
        description = self.description.strip()
        body = self.body.strip()
        opening = _squash(description).rstrip(" .…!?")
        if opening and opening in _squash(body[: len(description) * 3]):
            description = ""
        text = f"{description}\n\n{body}" if description and body else description or body
        return truncate_excerpt(text, max_chars)


def parse_datetime(value: str | None) -> datetime | None:
    """ISO 8601 / W3C datetime, date-only included; naive values are taken as UTC."""
    text = (value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def parse_page(html: str) -> PageMeta:
    parser = _PageParser()
    parser.feed(html)
    parser.close()

    meta = parser.meta
    articles = _article_objects(_json_ld_objects(parser.json_ld))
    title = meta.get("og:title") or _first_text(articles, "headline") or parser.title
    description = (
        meta.get("og:description")
        or meta.get("description")
        or _first_text(articles, "description")
    )
    published = parse_datetime(meta.get("article:published_time")) or parse_datetime(
        _first_text(articles, "datePublished")
    )
    return PageMeta(
        title=" ".join(title.split()),
        description=" ".join(description.split()),
        published=published,
        body="\n\n".join(parser.paragraphs),
    )


async def fetch_page(url: str, ctx: FetchContext) -> PageMeta:
    """One GET through the shared fetcher: its retries, pacing and the source's deadline.

    Raises `SourceUnavailable` like any other fetch; callers decide what a missing
    page costs them.
    """
    response = await ctx.fetcher.get(url, deadline=ctx.deadline)
    # A long page is real parsing work; keep it off the event loop.
    return await asyncio.to_thread(parse_page, response.text)


class _PageParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.meta: dict[str, str] = {}
        self.title = ""
        self.json_ld: list[str] = []
        self.paragraphs: list[str] = []
        self._title_parts: list[str] | None = None
        self._title_seen = False
        self._json_ld_parts: list[str] | None = None
        self._article_depth = 0
        self._paragraph: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = {name.lower(): value or "" for name, value in attrs}
        if tag == "meta":
            key = (attributes.get("property") or attributes.get("name") or "").strip().lower()
            if key and "content" in attributes and key not in self.meta:
                self.meta[key] = attributes["content"].strip()
        elif tag == "title" and not self._title_seen:
            self._title_parts = []
        elif tag == "script" and attributes.get("type", "").strip().lower() == (
            "application/ld+json"
        ):
            self._json_ld_parts = []
        elif tag == "article":
            self._article_depth += 1
        elif tag == "p" and self._article_depth:
            self._flush_paragraph()
            self._paragraph = []
        elif tag == "br" and self._paragraph is not None:
            self._paragraph.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag == "title" and self._title_parts is not None:
            self.title = " ".join("".join(self._title_parts).split())
            self._title_parts = None
            self._title_seen = True
        elif tag == "script" and self._json_ld_parts is not None:
            self.json_ld.append("".join(self._json_ld_parts))
            self._json_ld_parts = None
        elif tag == "p":
            self._flush_paragraph()
        elif tag == "article" and self._article_depth:
            self._flush_paragraph()
            self._article_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._title_parts is not None:
            self._title_parts.append(data)
        if self._json_ld_parts is not None:
            self._json_ld_parts.append(data)
        if self._paragraph is not None:
            self._paragraph.append(data)

    def _flush_paragraph(self) -> None:
        if self._paragraph is None:
            return
        text = " ".join("".join(self._paragraph).split())
        self._paragraph = None
        if len(text.split()) >= _MIN_PARAGRAPH_WORDS:
            self.paragraphs.append(text)


def _json_ld_objects(blocks: list[str]) -> list[dict[str, Any]]:
    """Every object in the page's JSON-LD, in document order, `@graph` flattened."""
    objects: list[dict[str, Any]] = []
    for block in blocks:
        try:
            pending: list[Any] = [json.loads(block)]
        except ValueError:
            continue
        while pending:
            node = pending.pop(0)
            if isinstance(node, list):
                pending[:0] = node
            elif isinstance(node, dict):
                objects.append(node)
                graph = node.get("@graph")
                if isinstance(graph, list):
                    pending[:0] = graph
    return objects


def _article_objects(objects: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The article itself, not the WebSite or Organization blocks around it — whose
    `description` describes the whole site."""
    return [obj for obj in objects if "headline" in obj or "datePublished" in obj]


def _first_text(objects: list[dict[str, Any]], key: str) -> str:
    for obj in objects:
        value = obj.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _squash(text: str) -> str:
    return " ".join(text.split()).casefold()
