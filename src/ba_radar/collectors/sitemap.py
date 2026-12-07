"""Sitemap collector (method `sitemap`) — for sites that publish no feed.

A site without RSS still keeps a sitemap, because search engines depend on it, and
unlike page markup it survives a redesign. anthropic.com is the case in point: no feed
anywhere, and a complete sitemap that its robots.txt points to (DECISIONS.md D-34).

New means a URL appearing under `path` for the first time — not a moving `lastmod`.
On anthropic.com 52 news URLs changed `lastmod` in the month to 2026-11-30, and 49 of
them were older posts being edited.

- Only direct children of `path` are collected (`/news/<slug>`): the section page
  itself and sub-indexes such as `/research/team/<name>` are not posts.
- URLs already seen are kept, hashed, in the source's method-private cursor. With no
  usable cursor — first run, a reset, or `path` changed — a baseline is taken: every
  listed URL counts as seen except those whose `lastmod` is inside the run's window,
  which are treated as new.
- Each new URL costs one page fetch for its title, description and opening paragraphs
  (`collectors.page`). At most `max_items_per_source` pages are read per run; the rest,
  and any page whose fetch failed, stay unseen and are tried again on the next run.
- A page dated more than `STALE_AFTER` ago is skipped as not news, whatever its URL
  says: it is a moved or re-listed archive page, as when Anthropic folded
  /engineering/ into /research/.
- The item's date is the sitemap `lastmod`. For a URL first seen today that is when
  it went live, whereas a page's own `datePublished` has been seen to differ from the
  date it displays by weeks.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit
from xml.etree import ElementTree

from ba_radar.collectors.base import FetchContext, FetchResult, register
from ba_radar.collectors.http import SourceUnavailable
from ba_radar.collectors.page import fetch_page, parse_datetime
from ba_radar.models import RawItem, Source, SourceMethod, SourceState

STALE_AFTER = timedelta(days=30)

_CURSOR_VERSION = 1
# 48 bits of SHA-256 per URL: no realistic collision across a few thousand URLs, and
# a third the size of the paths themselves in a database that is committed every run.
_KEY_CHARS = 12
_UNDATED = datetime.min.replace(tzinfo=UTC)


@dataclass(frozen=True)
class SitemapEntry:
    url: str
    path: str  # URL path without a trailing slash
    lastmod: datetime | None


def parse_sitemap(content: bytes) -> list[SitemapEntry]:
    """The `<url>` entries of a `<urlset>`.

    A `<sitemapindex>` is refused rather than followed: an index can name hundreds of
    child sitemaps, and the source should point at the one that lists its section.
    """
    try:
        root = ElementTree.fromstring(content)
    except ElementTree.ParseError as exc:
        raise ValueError(f"sitemap did not parse: {exc}") from exc

    kind = _local_name(root.tag)
    if kind == "sitemapindex":
        raise ValueError(
            "url is a sitemap index; point it at the child sitemap that lists the section"
        )
    if kind != "urlset":
        raise ValueError(f"not a sitemap: the root element is <{kind}>")

    entries: list[SitemapEntry] = []
    for node in root:
        if _local_name(node.tag) != "url":
            continue
        loc = lastmod = ""
        for child in node:
            name = _local_name(child.tag)
            if name == "loc":
                loc = (child.text or "").strip()
            elif name == "lastmod":
                lastmod = (child.text or "").strip()
        if loc:
            entries.append(
                SitemapEntry(
                    url=loc,
                    path=urlsplit(loc).path.rstrip("/"),
                    lastmod=parse_datetime(lastmod),
                )
            )
    return entries


def section_prefix(path: str) -> str:
    """`news`, `/news` and `/news/` all mean the section `/news/`."""
    stripped = path.strip().strip("/")
    return f"/{stripped}/" if stripped else "/"


def in_section(path: str, prefix: str) -> bool:
    """True for a direct child of the section: `/news/<slug>`, nothing deeper."""
    if not path.startswith(prefix):
        return False
    rest = path[len(prefix) :]
    return bool(rest) and "/" not in rest


class SitemapCollector:
    method = SourceMethod.SITEMAP

    async def fetch(self, source: Source, state: SourceState, ctx: FetchContext) -> FetchResult:
        assert source.url is not None and source.path is not None  # Source validation

        # No conditional request: URLs deferred by the per-run cap are only found by
        # reading the sitemap again, and a 304 would hide them until the site changed.
        response = await ctx.fetcher.get(source.url, deadline=ctx.deadline)
        entries = await asyncio.to_thread(parse_sitemap, response.content)

        new_state = state.model_copy(
            update={
                "last_success_at": ctx.now,
                "consecutive_failures": 0,
                "last_error": None,
            }
        )

        prefix = section_prefix(source.path)
        section = {entry.path: entry for entry in entries if in_section(entry.path, prefix)}
        if not section:
            # Keep the cursor: an empty section is more likely a site hiccup or a typo
            # in `path` than every post being deleted.
            return FetchResult(
                items=[], state=new_state, warnings=[f"the sitemap lists nothing under {prefix}"]
            )

        keys = {path: _key(path) for path in section}
        seen = _load_seen(state.cursor, prefix)
        if seen is None:
            # Baseline: what changed inside the window is new, everything else is not.
            fresh = {
                path
                for path, entry in section.items()
                if entry.lastmod is not None and entry.lastmod > ctx.since
            }
            seen = {keys[path] for path in section if path not in fresh}
        else:
            seen &= set(keys.values())  # forget URLs the sitemap no longer lists

        pending = sorted(
            (entry for path, entry in section.items() if keys[path] not in seen),
            key=lambda entry: entry.lastmod or _UNDATED,
            reverse=True,
        )

        items: list[RawItem] = []
        failures: list[str] = []
        stale = 0
        attempted = 0
        limit = ctx.settings.max_items_per_source

        for entry in pending:
            if attempted >= limit or time.monotonic() >= ctx.deadline:
                break
            attempted += 1
            try:
                page = await fetch_page(entry.url, ctx)
            except SourceUnavailable as exc:
                failures.append(str(exc))
                continue

            seen.add(keys[entry.path])
            dated = page.published or entry.lastmod
            if dated is not None and dated < ctx.now - STALE_AFTER:
                stale += 1
                continue

            items.append(
                RawItem(
                    url=entry.url,
                    title=page.title or _title_from_slug(entry.path),
                    published_at=entry.lastmod or page.published or ctx.now,
                    excerpt=page.excerpt(),
                )
            )

        warnings: list[str] = []
        if failures:
            warnings.append(
                f"{len(failures)} page(s) under {prefix} not read, tried again next run "
                f"(first: {failures[0]})"
            )
        if left := len(pending) - attempted:
            warnings.append(
                f"{left} new URL(s) under {prefix} left for the next run "
                f"(per-run limit {limit}, or the source deadline)"
            )
        if stale:
            warnings.append(
                f"{stale} page(s) under {prefix} dated over {STALE_AFTER.days} days ago "
                f"skipped as not news"
            )

        new_state = new_state.model_copy(
            update={
                "cursor": _dump_seen(seen, prefix),
                # A sitemap is a snapshot, so the cursor is when it was taken. It only
                # bounds a baseline's window; a publish date here would make a quiet
                # section read as a skipped window to `_compute_since`.
                "last_seen_at": ctx.now,
            }
        )
        return FetchResult(items=items, state=new_state, warnings=warnings)


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _key(path: str) -> str:
    return hashlib.sha256(path.encode("utf-8")).hexdigest()[:_KEY_CHARS]


def _load_seen(cursor: str | None, prefix: str) -> set[str] | None:
    """The seen-URL keys, or None when there is no cursor this section can use."""
    if not cursor:
        return None
    try:
        data = json.loads(cursor)
    except ValueError:
        return None
    if (
        not isinstance(data, dict)
        or data.get("v") != _CURSOR_VERSION
        or data.get("path") != prefix
        or not isinstance(data.get("seen"), list)
    ):
        return None
    return {key for key in data["seen"] if isinstance(key, str)}


def _dump_seen(seen: set[str], prefix: str) -> str:
    return json.dumps(
        {"v": _CURSOR_VERSION, "path": prefix, "seen": sorted(seen)}, separators=(",", ":")
    )


def _title_from_slug(path: str) -> str:
    slug = path.rsplit("/", 1)[-1]
    return slug.replace("-", " ").strip().capitalize() or path


register(SitemapCollector())
