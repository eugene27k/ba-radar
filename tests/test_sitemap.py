"""The `sitemap` collector (DECISIONS.md D-34) — no network."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import respx

from ba_radar.collectors import FetchContext, HttpFetcher
from ba_radar.collectors.base import FetchResult
from ba_radar.collectors.sitemap import (
    SitemapCollector,
    in_section,
    parse_sitemap,
    section_prefix,
)
from ba_radar.models import Source, SourceMethod, SourceState
from ba_radar.settings import CollectionSettings, Settings

from .conftest import fixture_bytes, make_source

NOW = datetime(2026, 8, 3, 12, 0, tzinfo=UTC)
SINCE = NOW - timedelta(days=2)
SITEMAP_URL = "https://example.com/sitemap.xml"

# The fixture's /news/ section, as (path, lastmod).
FIXTURE_NEWS = [
    ("fresh-post", "2026-08-03T09:00:00.000Z"),
    ("edited-post", "2026-08-03T08:00:00.000Z"),
    ("old-post", "2026-06-01T08:00:00.000Z"),
    ("undated-post", None),
]


def collection(**overrides: object) -> CollectionSettings:
    settings = Settings.load().collection
    settings.retry_interval_seconds = 0  # keep failing-page tests fast
    for name, value in overrides.items():
        setattr(settings, name, value)
    return settings


def news_source(path: str = "/news/") -> Source:
    return make_source(
        "news", name="Example News", method=SourceMethod.SITEMAP, url=SITEMAP_URL, path=path
    )


def urlset(entries: list[tuple[str, str | None]]) -> bytes:
    rows = "".join(
        f"<url><loc>https://example.com/news/{slug}</loc>"
        + (f"<lastmod>{lastmod}</lastmod>" if lastmod else "")
        + "</url>"
        for slug, lastmod in entries
    )
    xml = f"<urlset xmlns='http://www.sitemaps.org/schemas/sitemap/0.9'>{rows}</urlset>"
    return xml.encode()


def article(title: str, published: str = "2026-08-03") -> str:
    return (
        f'<html><head><meta property="og:title" content="{title}">'
        f'<meta property="og:description" content="What {title} is about.">'
        f'<meta property="article:published_time" content="{published}"></head>'
        "<body><article><p>The opening paragraph of this post has enough words to count."
        "</p></article></body></html>"
    )


def page_route(slug: str, response: httpx.Response) -> respx.Route:
    return respx.get(f"https://example.com/news/{slug}").mock(return_value=response)


async def collect(
    source: Source, state: SourceState, settings: CollectionSettings | None = None
) -> FetchResult:
    settings = settings or collection()
    async with HttpFetcher(settings) as fetcher:
        ctx = FetchContext(
            fetcher=fetcher,
            settings=settings,
            since=SINCE,
            now=NOW,
            deadline=time.monotonic() + 60,
        )
        return await SitemapCollector().fetch(source, state, ctx)


def test_sitemap_parsing_and_the_section_rule() -> None:
    entries = {entry.path: entry for entry in parse_sitemap(fixture_bytes("sitemap.xml"))}

    assert entries["/news/fresh-post"].lastmod == datetime(2026, 8, 3, 9, 0, tzinfo=UTC)
    assert entries["/news/undated-post"].lastmod is None
    assert "" in entries  # the home page, path "/" without its slash

    assert section_prefix("news") == section_prefix("/news") == "/news/"
    assert section_prefix("/") == "/"
    # Direct children only: the section page and sub-indexes are not posts.
    assert in_section("/news/fresh-post", "/news/")
    assert not in_section("/news", "/news/")
    assert not in_section("/research/team/alignment", "/research/")
    assert in_section("/research/a-paper", "/research/")


@respx.mock
async def test_first_run_takes_a_baseline_and_collects_only_what_changed_in_the_window() -> None:
    respx.get(SITEMAP_URL).mock(
        return_value=httpx.Response(200, content=fixture_bytes("sitemap.xml"))
    )
    fresh = page_route("fresh-post", httpx.Response(200, text=article("Fresh post")))
    # Changed inside the window, but an old post: an edit, not news.
    edited = page_route(
        "edited-post", httpx.Response(200, text=article("Edited post", "2026-05-01"))
    )
    old = page_route("old-post", httpx.Response(200, text=article("Old post")))
    undated = page_route("undated-post", httpx.Response(200, text=article("Undated post")))

    result = await collect(news_source(), SourceState(source_id="news"))

    assert [item.title for item in result.items] == ["Fresh post"]
    item = result.items[0]
    assert item.url == "https://example.com/news/fresh-post"
    assert item.published_at == datetime(2026, 8, 3, 9, 0, tzinfo=UTC)  # lastmod, not the page
    assert "opening paragraph" in item.excerpt
    assert fresh.call_count == 1 and edited.call_count == 1
    # Outside the window at baseline: recorded as seen, never fetched.
    assert old.call_count == 0 and undated.call_count == 0
    assert any("dated over 30 days ago" in w for w in result.warnings)

    assert result.state is not None
    assert result.state.last_seen_at == NOW
    assert result.state.last_success_at == NOW


@respx.mock
async def test_a_later_run_collects_new_urls_whatever_their_lastmod_and_ignores_edits() -> None:
    sitemap = respx.get(SITEMAP_URL).mock(
        return_value=httpx.Response(200, content=fixture_bytes("sitemap.xml"))
    )
    page_route("fresh-post", httpx.Response(200, text=article("Fresh post")))
    edited = page_route(
        "edited-post", httpx.Response(200, text=article("Edited post", "2026-05-01"))
    )
    first = await collect(news_source(), SourceState(source_id="news"))
    assert first.state is not None

    # Next run: an old post edited again, and a new post listed with an old lastmod.
    sitemap.return_value = httpx.Response(
        200,
        content=urlset(
            [
                ("fresh-post", "2026-08-03T09:00:00.000Z"),
                ("edited-post", "2026-08-03T11:30:00.000Z"),
                ("old-post", "2026-06-01T08:00:00.000Z"),
                ("undated-post", None),
                ("listed-late", "2026-07-30T08:00:00.000Z"),
            ]
        ),
    )
    late = page_route("listed-late", httpx.Response(200, text=article("Listed late", "2026-07-30")))

    second = await collect(news_source(), first.state)

    assert [item.title for item in second.items] == ["Listed late"]
    assert late.call_count == 1
    assert edited.call_count == 1  # only from the first run's baseline window
    assert second.warnings == []

    # And a third run over the same sitemap reads no pages at all.
    third = await collect(news_source(), second.state or first.state)
    assert third.items == []
    assert late.call_count == 1


@respx.mock
async def test_a_page_that_fails_stays_unseen_and_is_tried_again() -> None:
    respx.get(SITEMAP_URL).mock(
        return_value=httpx.Response(200, content=fixture_bytes("sitemap.xml"))
    )
    fresh = page_route("fresh-post", httpx.Response(503))
    page_route("edited-post", httpx.Response(200, text=article("Edited post", "2026-05-01")))

    first = await collect(news_source(), SourceState(source_id="news"))

    assert first.items == []
    assert any("not read, tried again next run" in w for w in first.warnings)
    assert first.state is not None

    fresh.return_value = httpx.Response(200, text=article("Fresh post"))
    second = await collect(news_source(), first.state)

    assert [item.title for item in second.items] == ["Fresh post"]


@respx.mock
async def test_the_per_run_limit_defers_the_rest_to_the_next_run() -> None:
    sitemap = respx.get(SITEMAP_URL).mock(return_value=httpx.Response(200, content=urlset([])))
    # An empty section on the first run: nothing to baseline yet, and a warning.
    empty = await collect(news_source(), SourceState(source_id="news"))
    assert any("lists nothing under /news/" in w for w in empty.warnings)

    sitemap.return_value = httpx.Response(200, content=urlset([("seed", "2026-01-01")]))
    seeded = await collect(news_source(), SourceState(source_id="news"))
    assert seeded.items == [] and seeded.state is not None

    posts = [(f"post-{n}", f"2026-08-03T0{n}:00:00Z") for n in range(1, 5)]
    for slug, _ in posts:
        page_route(slug, httpx.Response(200, text=article(slug)))
    sitemap.return_value = httpx.Response(200, content=urlset([("seed", "2026-01-01"), *posts]))
    limited = collection(max_items_per_source=2)

    second = await collect(news_source(), seeded.state, limited)
    assert [item.title for item in second.items] == ["post-4", "post-3"]  # newest first
    assert any("2 new URL(s) under /news/ left for the next run" in w for w in second.warnings)

    third = await collect(news_source(), second.state or seeded.state, limited)
    assert [item.title for item in third.items] == ["post-2", "post-1"]
    assert third.warnings == []


@respx.mock
async def test_a_newly_listed_archive_page_is_not_news_and_is_not_retried() -> None:
    sitemap = respx.get(SITEMAP_URL).mock(
        return_value=httpx.Response(200, content=urlset([("seed", "2026-01-01")]))
    )
    seeded = await collect(news_source(), SourceState(source_id="news"))
    assert seeded.state is not None

    sitemap.return_value = httpx.Response(
        200, content=urlset([("seed", "2026-01-01"), ("moved", "2026-08-03T10:00:00Z")])
    )
    moved = page_route("moved", httpx.Response(200, text=article("Moved", "2025-01-01")))

    second = await collect(news_source(), seeded.state)
    assert second.items == []
    assert any("skipped as not news" in w for w in second.warnings)

    third = await collect(news_source(), second.state or seeded.state)
    assert third.items == [] and moved.call_count == 1


@respx.mock
async def test_a_cursor_for_another_path_means_a_fresh_baseline() -> None:
    respx.get(SITEMAP_URL).mock(
        return_value=httpx.Response(200, content=fixture_bytes("sitemap.xml"))
    )
    page_route("fresh-post", httpx.Response(200, text=article("Fresh post")))
    page_route("edited-post", httpx.Response(200, text=article("Edited post", "2026-05-01")))
    old = page_route("old-post", httpx.Response(200, text=article("Old post")))
    state = SourceState(source_id="news", cursor='{"v":1,"path":"/research/","seen":[]}')

    result = await collect(news_source(), state)

    assert [item.title for item in result.items] == ["Fresh post"]
    assert old.call_count == 0


@respx.mock
async def test_an_empty_section_keeps_the_cursor() -> None:
    cursor = '{"v":1,"path":"/news/","seen":["abc"]}'
    respx.get(SITEMAP_URL).mock(return_value=httpx.Response(200, content=urlset([])))

    result = await collect(news_source(), SourceState(source_id="news", cursor=cursor))

    assert result.items == []
    assert result.state is not None and result.state.cursor == cursor


@respx.mock
async def test_a_sitemap_index_is_refused_with_a_pointer_to_the_fix() -> None:
    index = (
        "<sitemapindex xmlns='http://www.sitemaps.org/schemas/sitemap/0.9'>"
        "<sitemap><loc>https://example.com/sitemap-news.xml</loc></sitemap></sitemapindex>"
    )
    respx.get(SITEMAP_URL).mock(return_value=httpx.Response(200, text=index))

    with pytest.raises(ValueError, match="sitemap index"):
        await collect(news_source(), SourceState(source_id="news"))
