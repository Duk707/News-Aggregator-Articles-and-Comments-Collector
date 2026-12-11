"""Deterministic coverage for article-level metadata and delayed MSN head tags."""

import json
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.browser import BrowserManager
from src.collectors import msn as msn_module
from src.collectors.msn import MSNAdapter
from src.collectors.yahoo import YahooAdapter
from src.extraction.metadata import normalize_publication_datetime


MSN_URL = "https://www.msn.com/en-us/news/education/test/ar-AA1WCoGY"
YAHOO_URL = "https://tech.yahoo.com/ai/articles/kira-123.html"
HEADLINE = "Districts test the Kira Learning platform"
BODY = "Teachers in the district discussed the classroom technology pilot with the school board this week."
DATE = "2026-12-05T12:10:30Z"


def fake_msn(monkeypatch, head_at, *, timeout=5000, cancel=None, final_fields=None):
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(msn_module, "time", SimpleNamespace(monotonic=lambda: clock.now))
    manager = Mock(navigation_timeout_ms=timeout)
    manager._check_access_or_captcha.side_effect = BrowserManager()._check_access_or_captcha
    context = manager.create_context.return_value
    page = context.new_page.return_value
    page.url = MSN_URL
    page.goto.return_value = SimpleNamespace(status=200)

    def evaluate(expression, *args):
        if expression == msn_module._PAGE_PARAGRAPHS:
            return [BODY] if clock.now == 0 else ["Unrelated recommendation loaded after the body checkpoint."]
        if expression == msn_module._READ_HEADLINE:
            return HEADLINE
        return head_at(clock.now)

    def snapshot():
        fields = final_fields if final_fields is not None and clock.now else head_at(clock.now)
        tags = "".join(f'<meta property="{msn_module._MSN_HEAD_FIELDS[key][0]}" content="{value}">'
                       for key, value in fields.items())
        return f"<html><head>{tags}</head><body><aside><p>Unrelated recommendation.</p></aside></body></html>"

    def advance(milliseconds):
        clock.now += milliseconds / 1000
        if cancel and clock.now >= .15:
            cancel.set()

    page.evaluate.side_effect = evaluate
    page.content.side_effect = snapshot
    page.wait_for_timeout.side_effect = advance
    result = MSNAdapter().load_article(MSN_URL, manager, cancel_event=cancel)
    context.close.assert_called_once()
    return result, clock.now, page


def test_msn_body_ready_before_date_and_author(monkeypatch):
    def fields(now):
        if now < .15:
            return {}
        if now < .30:
            return {"date": DATE, "publisher": "Fixture Publisher"}
        return {"date": DATE, "publisher": "Fixture Publisher", "author": "Sam Example"}

    result, elapsed, page = fake_msn(monkeypatch, fields)
    assert result.success and .30 <= elapsed < .55
    assert page.content.call_count == 2
    adapter = MSNAdapter()
    assert adapter.extract_article_body(result.html).text == BODY
    meta = adapter.extract_metadata(result.html, MSN_URL)
    assert (meta.title, meta.publication_datetime, meta.author, meta.original_publisher) == (
        HEADLINE, DATE, "Sam Example", "Fixture Publisher",
    )
    assert any("verified in the final" in note for note in result.diagnostic_notes)


@pytest.mark.parametrize(("field", "outcome", "expected"), [
    ({}, "readiness budget expired", None),
    ({"date": "2026-02-30T09:00:00Z"}, "invalid timestamp", None),
    ({"date": "1796472630000", "publisher": "Fixture"}, "optional metadata window", "2026-12-05T12:10:30Z"),
])
def test_msn_absent_and_invalid_metadata(monkeypatch, field, outcome, expected):
    result, elapsed, _ = fake_msn(monkeypatch, lambda _: field, timeout=600)
    assert result.success and elapsed <= .601
    assert any(outcome in note for note in result.diagnostic_notes)
    assert MSNAdapter().extract_metadata(result.html, MSN_URL).publication_datetime == expected


def test_msn_cancelled_during_metadata_closes_context(monkeypatch):
    result, elapsed, _ = fake_msn(monkeypatch, lambda _: {}, cancel=Event())
    assert not result.success and result.error_type == "CANCELLED" and elapsed <= .225


@pytest.mark.parametrize("conflict", ["unrelated", "changed"])
def test_msn_uses_only_consistent_requested_metadata(monkeypatch, conflict):
    valid = {"date": DATE, "author": "Sam Example", "publisher": "Fixture Publisher"}
    if conflict == "unrelated":
        input_fields = {**valid, "url": MSN_URL.replace("AA1WCoGY", "AA9Other")}
        final_fields = None
        expected_note = "declared article differs"
    else:
        input_fields, final_fields = valid, {**valid, "date": "2026-12-03"}
        expected_note = "changed before final capture"
    result, _, _ = fake_msn(monkeypatch, lambda now: input_fields if now else {}, final_fields=final_fields)
    assert result.success and any(expected_note in note for note in result.diagnostic_notes)
    assert MSNAdapter().extract_article_body(result.html).text == BODY
    assert MSNAdapter().extract_metadata(result.html, MSN_URL).publication_datetime is None


def yahoo_page(entities, head="", body=""):
    return f'<html><head>{head}<script type="application/ld+json">{json.dumps(entities)}</script></head><body>{body}</body></html>'


def test_yahoo_selects_matching_article_entity_as_a_unit():
    entities = {"@graph": [
        {"@type": "WebSite", "name": "Yahoo Tech"},
        {"@type": "NewsArticle", "headline": "Recommended story", "author": "Wrong", "datePublished": "2023-12-01",
         "url": "https://tech.yahoo.com/ai/articles/related-456.html"},
        {"@type": ["Article", "NewsArticle"], "headline": HEADLINE, "author": {"name": "Ray Example"},
         "datePublished": DATE, "url": YAHOO_URL},
    ]}
    meta = YahooAdapter().extract_metadata(yahoo_page(entities, "<title>Yahoo Tech</title>"), YAHOO_URL)
    assert (meta.title, meta.author, meta.publication_datetime) == (HEADLINE, "Ray Example", DATE)


def test_yahoo_rejects_ambiguous_entities_and_unrelated_headings():
    entities = [{"@type": "NewsArticle", "headline": title, "datePublished": DATE} for title in ("Story A", "Story B")]
    entities.append({"@type": "WebSite", "name": "Regional Daily"})
    html = yahoo_page(entities, "<title>Regional Daily</title>",
                      "<nav><h1>Menu</h1></nav><aside><article><h1>Recommendation</h1></article></aside>")
    meta = YahooAdapter().extract_metadata(html, YAHOO_URL)
    assert meta.title is None and meta.publication_datetime is None
    assert "Article headline could not be verified." in meta.diagnostic_notes


def test_authoritative_article_heading_precedes_conflicting_generic_social_fields():
    html = yahoo_page([], '<title>Website</title><meta property="og:title" content="Different story">',
                      f"<article><h1>{HEADLINE}</h1><p>{BODY}</p></article>")
    assert YahooAdapter().extract_metadata(html, YAHOO_URL).title == HEADLINE


@pytest.mark.parametrize("value", ["2026-02-30", "2026-12-05 garbage", "4 days ago", "2026-12-05T25:00:00Z"])
def test_invalid_calendar_and_relative_publication_dates(value):
    assert normalize_publication_datetime(value) is None
