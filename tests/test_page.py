"""Article-page metadata (`collectors.page`) — no network."""

from __future__ import annotations

from datetime import UTC, datetime

from ba_radar.collectors.page import PageMeta, parse_datetime, parse_page

from .conftest import fixture_text


def test_open_graph_and_article_paragraphs() -> None:
    page = parse_page(fixture_text("article.html"))

    assert page.title == "Fresh post: specs as the source of truth"
    assert page.description == "Why the spec, not the code, is what agents should be held to."
    # article:published_time outranks the JSON-LD date.
    assert page.published == datetime(2026, 8, 3, tzinfo=UTC)
    # Labels and dates inside <article> are not text; navigation outside it is not either.
    assert page.body.startswith("Agents follow a specification")
    assert "reviews a spec before any code" in page.body
    assert "Engineering" not in page.body
    assert "Aug 3, 2026" not in page.body
    assert "navigation" not in page.body


def test_json_ld_fills_in_when_open_graph_is_missing() -> None:
    html = """<html><head><title>Fallback title | Example</title>
    <script type="application/ld+json">{"@context": "https://schema.org", "@graph": [
      {"@type": "WebSite", "description": "Describes the whole site"},
      {"@type": "BlogPosting", "headline": "From JSON-LD", "datePublished": "2026-08-02",
       "description": "The post's own description."}]}</script>
    </head><body></body></html>"""

    page = parse_page(html)

    assert page.title == "From JSON-LD"
    # The site-wide WebSite block must not supply the post's description.
    assert page.description == "The post's own description."
    assert page.published == datetime(2026, 8, 2, tzinfo=UTC)


def test_title_tag_is_the_last_resort_and_broken_json_ld_is_ignored() -> None:
    html = """<html><head><title>Only a title</title>
    <script type="application/ld+json">{not json</script></head>
    <body><svg><title>Logo</title></svg></body></html>"""

    page = parse_page(html)

    assert page.title == "Only a title"
    assert page.published is None
    assert page.excerpt() == ""


def test_excerpt_does_not_repeat_a_description_the_page_opens_with() -> None:
    page = PageMeta(
        description="We are launching the thing.",
        body="We are launching the thing. It does a lot.\n\nMore text.",
    )
    assert page.excerpt() == "We are launching the thing. It does a lot. More text."

    # Seen live: the description is the first sentence cut short, full stop added.
    body = "Today the company priced its offering of Class A stock at $40 a share."
    page = PageMeta(
        description="Today the company priced its offering of Class A stock.", body=body
    )
    assert page.excerpt() == body


def test_excerpt_leads_with_a_distinct_description_and_respects_the_cap() -> None:
    page = PageMeta(description="A summary.", body="word " * 1000)

    excerpt = page.excerpt(100)

    assert excerpt.startswith("A summary. word")
    assert len(excerpt) <= 100


def test_parse_datetime_accepts_what_sitemaps_and_pages_use() -> None:
    assert parse_datetime("2026-11-20T12:41:01.161Z") == datetime(
        2026, 11, 20, 12, 41, 1, 161000, tzinfo=UTC
    )
    assert parse_datetime("2026-11-24") == datetime(2026, 11, 24, tzinfo=UTC)
    assert parse_datetime("2026-11-24T10:00+02:00") == datetime(2026, 11, 24, 8, 0, tzinfo=UTC)
    assert parse_datetime("") is None
    assert parse_datetime(None) is None
    assert parse_datetime("yesterday") is None
