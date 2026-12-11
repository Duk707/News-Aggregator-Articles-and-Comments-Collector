"""Deterministic duplicate decisions at discovery, collection, and upload."""

from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch
from xml.sax.saxutils import escape

import pytest
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from src.browser import BrowserFetchResult, BrowserManager
from src.collectors.batch import BatchCollector
from src.collectors.identity import ArticleIdentity, IdentityIndex, IdentityRecord, canonicalize_url_key
from src.collectors.msn import MSNAdapter
from src.collectors.yahoo import YahooAdapter
from src.discovery.search import CandidateDiscoverer
from src.extraction.comments import CommentExtractionResult
from src.integrations.supabase import SupabaseClientConfig, SupabaseMapper, SupabaseUploader, SupabaseUrlChecker
from src.integrations.supabase.models import SupabaseArticleRow, SupabaseCommentRow, SupabaseStagingDataset
from src.integrations.supabase.url_checker import UrlCheckerSnapshot, UrlRetrievalStatus
from src.models.comment_status import CommentStatus


YAHOO = "https://news.yahoo.com/district-story-110000373.html"
MSN = "https://www.msn.com/en-us/news/education/school-district/ar-AA1WCoGY"
MSN_ALIAS = "https://www.msn.com/en-us/money/new-slug/ar-AA1WCoGY"
TITLE = "Fairfax County schools block AI searches on school laptops"
UUID = "3bb64183-23f6-31cd-a492-620f51edd400"
NOW = "2026-12-05T00:00:00Z"
BODY = "The school district confirmed an updated classroom technology policy during the public meeting."


def test_conservative_url_and_platform_identity():
    assert canonicalize_url_key(MSN) == canonicalize_url_key(MSN + "?utm_source=rss#read")
    assert ArticleIdentity.from_url(MSN).platform_key == ArticleIdentity.from_url(MSN_ALIAS).platform_key
    for other in (MSN_ALIAS.replace("en-us", "en-gb"), MSN_ALIAS.replace("en-us/", ""), MSN_ALIAS + "?edition=uk",
                  MSN_ALIAS.replace("/ar-", "/vi-")):
        assert ArticleIdentity.from_url(other).platform_key != ArticleIdentity.from_url(MSN).platform_key
    assert ArticleIdentity.from_url(YAHOO).platform_key is None
    assert ArticleIdentity.from_url(YAHOO, html=f'<header data-ylk="g:{UUID}"></header>').platform_key is None
    assert canonicalize_url_key("https://www.bing.com/news/apiclick.aspx?url=" + YAHOO) == YAHOO
    assert canonicalize_url_key("https://other.test/news/apiclick.aspx?url=" + YAHOO) != YAHOO
    assert canonicalize_url_key(YAHOO + "?x=1&x=2") != canonicalize_url_key(YAHOO + "?x=2&x=1")
    assert ArticleIdentity.from_url(YAHOO, canonical_url=MSN).aliases == ()
    assert ArticleIdentity.from_url(MSN, final_url=MSN.replace("en-us", "en-gb")).aliases == ()


def metadata(id_, url, hash_="existing", title=TITLE):
    return {"id": id_, "url": url, "title": title, "content_hash": hash_}


class OfflineDB:
    def __init__(self, rows=()):
        self.rows = list(rows)
        self.reads = []
        self.writes = []
        self.write_responses = []
        self.config = SupabaseClientConfig(url="https://example.invalid", publishable_key="sb_publishable_fixture")
        self.auth_token = None

    def is_authenticated(self):
        return False

    def get(self, table, params):
        assert table == "articles" and params["select"] == "id,url,title,content_hash"
        self.reads.append(params)
        cursor = int(params.get("id", "gt.0")[3:])
        return 200, [row for row in self.rows if row["id"] > cursor][:37]

    def post(self, table, payload, **options):
        self.writes.append((table, payload))
        result = self.write_responses.pop(0)
        return result() if callable(result) else result


@pytest.mark.parametrize("targeted", [False, True])
def test_discovery_scans_past_known_page_and_applies_same_admission(targeted):
    rows = [metadata(i, f"https://news.yahoo.com/known-{i}") for i in range(1, 111)] + [metadata(111, MSN)]
    db = OfflineDB(rows)
    snap = SupabaseUrlChecker(db).fetch_accessible_snapshot()
    assert snap.total_records_read == 111 and len(db.reads) == 4
    local = IdentityIndex()
    local.add(IdentityRecord(ArticleIdentity.from_url("https://news.yahoo.com/local.html")))

    def feed(_, *, params, **_kwargs):
        if params["first"] == 1:
            urls = [rows[-2]["url"], "https://news.yahoo.com/local.html"]
        else:
            urls = [YAHOO, MSN_ALIAS, "https://www.hepi.ac.uk/news/ai"]
        xml = "".join(f"<item><title>AI</title><link>{escape(url)}</link></item>" for url in urls)
        return SimpleNamespace(status_code=200, text=f"<rss><channel>{xml}</channel></rss>")

    discovery = CandidateDiscoverer()
    kwargs = {"target_yahoo": 2, "target_msn": 1} if targeted else {}
    candidates = discovery.discover("AI", max_candidates=3, http_fetcher=feed, supabase_snapshot=snap,
                                    local_index=local, max_pages_per_source=3, **kwargs)
    assert [row.url for row in candidates] == [YAHOO]
    assert discovery.last_diagnostics.yahoo.local_duplicates_excluded >= 1
    assert discovery.last_diagnostics.yahoo.db_duplicates_excluded >= 1
    assert discovery.last_diagnostics.yahoo.rejected_unsupported_urls >= 1
    assert not db.writes


def fake_fetch(url, *, final=None, html=None):
    return BrowserFetchResult(requested_url=url, final_url=final or url,
                              html=html or f"<article><h1>{TITLE}</h1><p>{BODY}</p></article>",
                              success=True, status_code=200, retrieved_at=NOW)


def no_comments(url, **_):
    return CommentExtractionResult(url=url, status=CommentStatus.NONE_PRESENT, timestamp=NOW)


def test_all_preflight_excluded_never_construct_browser():
    snapshot = SupabaseUrlChecker(OfflineDB([metadata(120, MSN)])).fetch_accessible_snapshot()
    factory = Mock(side_effect=AssertionError("must not start Chromium"))
    results = BatchCollector(browser_factory=factory).collect_urls(
        [MSN_ALIAS, "https://www.hepi.ac.uk/valid", "https://user@yahoo.com/article"],
        supabase_snapshot=snapshot, inter_article_delay=0,
    )
    assert len(results) == 3 and not any(row.success for row in results)
    assert results[0].matched_database_id == 120 and results[0].exclusion_stage == "pre-navigation"
    factory.assert_not_called()


@pytest.mark.parametrize("stage", ["after-navigation", "before-comments"])
def test_late_duplicate_leaves_slot_and_skips_comments(stage):
    alias = "https://news.yahoo.com/alias.html"
    index = IdentityIndex()
    index.add(IdentityRecord(ArticleIdentity.from_url(YAHOO, html=f'<meta name="caas-content-id" content="{UUID}">'),
                             122, TITLE, SupabaseMapper.compute_content_hash(BODY)))
    snapshot = UrlCheckerSnapshot(status=UrlRetrievalStatus.COMPLETE, identity_index=index)
    html = f'<article data-caas-content-id="{UUID}"><h1>{TITLE}</h1><p>{BODY}</p></article>'
    initial = fake_fetch(alias, final=YAHOO) if stage == "after-navigation" else fake_fetch(alias, html=html)
    another = "https://news.yahoo.com/independent.html"
    with (patch.object(YahooAdapter, "load_article", side_effect=[initial, fake_fetch(another)]),
          patch.object(YahooAdapter, "extract_comments", side_effect=no_comments) as comments):
        results = BatchCollector().collect_urls([alias, another], browser_manager=Mock(), max_articles=1,
                                                supabase_snapshot=snapshot, inter_article_delay=0)
    assert results[0].exclusion_stage == stage and results[0].matched_database_id == 122
    assert results[1].success
    assert comments.call_count == 1 and comments.call_args.kwargs["url"] == another


@pytest.mark.parametrize("destination", ["https://www.hepi.ac.uk/fixture", MSN])
def test_redirect_into_other_source_never_extracts(destination):
    with (patch.object(YahooAdapter, "load_article", return_value=fake_fetch(YAHOO, final=destination)),
          patch.object(YahooAdapter, "extract_metadata") as meta,
          patch.object(YahooAdapter, "extract_comments") as comments):
        result, = BatchCollector().collect_urls([YAHOO], browser_manager=Mock(), inter_article_delay=0)
    assert result.fetch_error_type == "UNSUPPORTED_REDIRECT"
    meta.assert_not_called()
    comments.assert_not_called()


def dataset():
    body_hash = SupabaseMapper.compute_content_hash(BODY)
    return SupabaseStagingDataset(
        articles=[SupabaseArticleRow(id=-1, url=YAHOO, title=TITLE, content=BODY, content_hash=body_hash),
                  SupabaseArticleRow(id=-2, url=MSN, title=TITLE, content=BODY, content_hash=body_hash)],
        comments=[SupabaseCommentRow(id=-10, article_id=-1, text="Yahoo comment"),
                  SupabaseCommentRow(id=-11, article_id=-2, text="MSN comment")],
    )


def test_current_dry_run_blocks_global_hash_and_rejects_stale_binding():
    data = dataset()
    db = OfflineDB([metadata(i, f"https://other.test/{i}", f"other-{i}", f"Other {i}") for i in range(1, 111)]
                   + [metadata(111, MSN_ALIAS, data.articles[1].content_hash)])
    uploader = SupabaseUploader(db)
    dry = uploader.run_dry_run(data)
    assert dry.snapshot_records_examined == 111
    assert dry.article_cases == {-1: "Case D", -2: "Case B"}
    assert not db.writes
    data.articles[0].title = "Changed after review"
    assert not uploader.execute_upload(data, dry).success and not db.writes


@pytest.mark.parametrize("ambiguous_outcome", [False, True])
def test_concurrent_reconciliation_withholds_comments(ambiguous_outcome):
    data = dataset()
    data.articles.pop()
    data.comments.pop()
    db = OfflineDB()
    uploader = SupabaseUploader(db)
    dry = uploader.run_dry_run(data)
    assert dry.article_cases == {-1: "Case A"}

    def reconcile():
        db.rows.append(metadata(201, YAHOO, data.articles[0].content_hash if ambiguous_outcome else "changed"))
        return (500, {}) if ambiguous_outcome else (409, {})

    db.write_responses.append(reconcile)
    result = uploader.execute_upload(data, dry)
    assert result.articles_inserted == 0 and result.comments_inserted == 0 and result.comments_skipped == 1
    assert result.article_results[0].status == ("linked" if ambiguous_outcome else "blocked")
    assert [table for table, _ in db.writes] == ["articles"]


@pytest.mark.parametrize(("response", "problem"), [
    (RuntimeError("navigation"), "NAVIGATION_ERROR"), (PlaywrightTimeoutError("timeout"), "TIMEOUT"),
    (None, "MISSING_RESPONSE"), (SimpleNamespace(status=404), "HTTP_ERROR"),
    (SimpleNamespace(status=403), "ACCESS_DENIED"), (SimpleNamespace(status=401), "ACCESS_DENIED"),
    (SimpleNamespace(status=200), "INCOMPLETE_HYDRATION"),
    (SimpleNamespace(status=200), "UNSUPPORTED_REDIRECT"), (SimpleNamespace(status=200), None),
])
def test_msn_navigation_and_context_lifecycle(response, problem):
    browser = Mock(navigation_timeout_ms=100)
    browser._check_access_or_captcha.side_effect = BrowserManager()._check_access_or_captcha
    context = browser.create_context.return_value
    page = context.new_page.return_value
    page.url = MSN.replace("en-us", "en-gb") if problem == "UNSUPPORTED_REDIRECT" else MSN
    page.content.return_value = "<article></article>"
    if problem is None:
        fields = {"date": "2026-12-05T12:00:00Z", "author": "Fixture author", "publisher": "Fixture publisher"}
        page.evaluate.side_effect = [[], [BODY], "Fixture headline", fields]
        page.content.side_effect = ["<article></article>", "<article></article>",
                                    '<head><meta property="article:published_time" content="2026-12-05T12:00:00Z">'
                                    '<meta property="article:author" content="Fixture author">'
                                    '<meta property="og:site_name" content="Fixture publisher"></head>']
    else:
        page.evaluate.side_effect = [[], []]
    if problem == "INCOMPLETE_HYDRATION":
        page.wait_for_function.side_effect = PlaywrightTimeoutError("hydration deadline")
    if isinstance(response, Exception):
        page.goto.side_effect = response
    else:
        page.goto.return_value = response
    result = MSNAdapter().load_article(MSN, browser)
    context.close.assert_called_once()
    assert result.error_type == problem and result.success == (problem is None)
    if problem is None:
        assert BODY in result.html
        page.wait_for_function.assert_called_once()
    if problem == "MISSING_RESPONSE":
        assert result.status_code is None
