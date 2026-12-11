import os
import time
import urllib.parse
from datetime import datetime, timezone
from typing import List, Optional, Any
from src.collectors.router import SourceRouter
from src.collectors.msn import MSNAdapter
from src.collectors.identity import ArticleIdentity, IdentityIndex, IdentityRecord, msn_identity_changed, platform_for_url
from src.models.extraction import ExtractionResult
from src.models.article import Article
from src.models.discovery_provenance import InputProvenance
from src.models.comment_status import CommentStatus
from src.utils.urls import normalize_url
from src.browser import BrowserManager
from src.config import CollectorConfig
from src.models.summary import CollectionSummary


def is_eligible_for_civic_fallback(clean_url: str) -> bool:
    """
    Evaluates whether an unsupported URL is eligible for post-fetch civic platform probing (Step 30A.1).
    Enforces strict exclusions:
    - Must be a valid public http/https URL.
    - Blocks localhost, loopback, private IP ranges (10.x, 172.16-31.x, 192.168.x, 169.254.x).
    - Requires an explicit civic/public-consultation path pattern (/projects/, /consultation/, /public-input/, /civic/, /discussion/, /topics/, /engage/).
    - Normal research topic_query is NOT sufficient by itself.
    """
    try:
        parsed = urllib.parse.urlparse(clean_url)
    except Exception:
        return False

    if parsed.scheme.lower() not in ("http", "https"):
        return False

    host = (parsed.hostname or "").lower().strip()
    if not host:
        return False

    # Private / Localhost / Loopback / Reserved target exclusions
    if (
        host in ("localhost", "127.0.0.1", "::1") or
        host.startswith("10.") or
        host.startswith("192.168.") or
        host.startswith("169.254.")
    ):
        return False

    if host.startswith("172."):
        parts = host.split(".")
        if len(parts) >= 2 and parts[1].isdigit():
            val = int(parts[1])
            if 16 <= val <= 31:
                return False

    # Explicit civic/public-consultation path pattern requirement
    path = (parsed.path or "").lower()
    civic_path_patterns = [
        "/projects/",
        "/consultation/",
        "/public-input/",
        "/civic/",
        "/discussion/",
        "/topics/",
        "/engage/"
    ]

    return any(pattern in path for pattern in civic_path_patterns) or host.startswith("engage.")


class BatchCollector:
    """
    Orchestrates batch collection across multiple URLs from lists or input files,
    using SourceRouter for adapter selection, enforcing operational safety controls
    (inter-article delays, max articles run limits, navigation timeouts), fault isolation,
    and deterministic duplicate handling.
    """

    def __init__(
        self,
        router: Optional[SourceRouter] = None,
        config: Optional[CollectorConfig] = None,
        *, allow_civic_fallback=False, browser_factory=None
    ):
        """
        Initializes BatchCollector with a SourceRouter and optional CollectorConfig.
        """
        self.router = router or SourceRouter()
        self.config = config or CollectorConfig()
        self.allow_civic_fallback = allow_civic_fallback and router is not None
        self.browser_factory = browser_factory or BrowserManager

    @staticmethod
    def create_summary(
        results: List[ExtractionResult],
        output_files: Optional[dict] = None,
        topic_query: Optional[str] = None
    ) -> CollectionSummary:
        """
        Derives a structured CollectionSummary immutably from batch ExtractionResult records.
        """
        return CollectionSummary.from_results(results, output_files=output_files, topic_query=topic_query)

    def collect_from_file(
        self,
        file_path: str = "data/input/urls.txt",
        browser_manager: Optional[BrowserManager] = None,
        max_comments: Optional[int] = None,
        max_articles: Optional[int] = None,
        inter_article_delay: Optional[float] = None,
        navigation_timeout_ms: Optional[int] = None,
        topic_query: Optional[str] = None
    ) -> List[ExtractionResult]:
        """
        Reads URLs line by line from a text file, ignoring empty lines and comments (#),
        and executes batch collection.
        """
        if not os.path.exists(file_path):
            timestamp = datetime.now(timezone.utc).isoformat()
            return [ExtractionResult(
                requested_url=file_path,
                success=False,
                comments_status=CommentStatus.EXTRACTION_ERROR,
                error_message=f"Input URL file not found: {file_path}",
                diagnostic_notes=[f"File path does not exist: {file_path}"],
                retrieved_at=timestamp
            )]

        urls: List[str] = []
        with open(file_path, "r", encoding="utf-8") as f:
            for line in f:
                line_str = line.strip()
                if line_str and not line_str.startswith("#"):
                    urls.append(line_str)

        return self.collect_urls(
            urls=urls,
            browser_manager=browser_manager,
            max_comments=max_comments,
            max_articles=max_articles,
            inter_article_delay=inter_article_delay,
            navigation_timeout_ms=navigation_timeout_ms,
            topic_query=topic_query
        )

    @staticmethod
    def _duplicate(identity, sources, stage, timestamp):
        for label, index in sources:
            for match in index.matches(identity):
                other = match.record.identity
                if other.platform != identity.platform:
                    continue
                if identity.platform_key and other.platform_key and identity.platform_key != other.platform_key:
                    continue
                database_id = match.record.id if label == "Supabase" else None
                reason = f"Duplicate URL skipped: {label}, {match.reason}"
                if database_id is not None:
                    reason += f" (database ID {database_id})"
                return ExtractionResult(
                    requested_url=identity.url, success=False, retrieved_at=timestamp,
                    error_message=reason, diagnostic_notes=[reason],
                    exclusion_stage=stage, duplicate_source=label, matched_database_id=database_id,
                )
        return None

    def collect_urls(
        self, urls: List[str], browser_manager: Optional[BrowserManager] = None,
        max_comments: Optional[int] = None, max_articles: Optional[int] = None,
        inter_article_delay: Optional[float] = None, navigation_timeout_ms: Optional[int] = None,
        topic_query: Optional[str] = None, progress_callback: Optional[Any] = None, *,
        supabase_snapshot=None, local_index=None, preflight_callback=None, cancel_event=None, input_provenance=None,
    ) -> List[ExtractionResult]:
        """Screen all submitted URLs before opening an owned browser."""
        results = {}
        eligible = []
        seen = IdentityIndex()
        extracted = IdentityIndex()
        ordered_sources = []
        if supabase_snapshot is not None and supabase_snapshot.is_verified_accessible:
            ordered_sources.append(("Supabase", supabase_snapshot.identity_index))
        if local_index is not None:
            ordered_sources.append(("local history", local_index))
        verified_sources = tuple(ordered_sources)
        post_load_sources = (*verified_sources, ("within-run", extracted))

        def report(position, result):
            results[position] = result
            if progress_callback:
                try:
                    progress_callback(len(results), len(urls), result)
                except Exception:
                    pass

        def skip(url, reason, timestamp, status=CommentStatus.UNKNOWN, stage="pre-navigation"):
            return ExtractionResult(requested_url=url, success=False, error_message=reason,
                                    diagnostic_notes=[reason], retrieved_at=timestamp, comments_status=status,
                                    exclusion_stage=stage)

        if supabase_snapshot is not None and not supabase_snapshot.is_verified_accessible:
            timestamp = datetime.now(timezone.utc).isoformat()
            for position, url in enumerate(urls):
                report(position, skip(url, "Database verification incomplete; no browser started.", timestamp))
            return list(results.values())

        valid = 0
        for position, raw_url in enumerate(urls):
            url = normalize_url(raw_url)
            timestamp = datetime.now(timezone.utc).isoformat()
            routing, adapter = self.router.route(url)
            valid += int(routing.is_valid)
            if not routing.supported and not (
                self.allow_civic_fallback and routing.is_valid and is_eligible_for_civic_fallback(url)
            ):
                report(position, skip(url, routing.error_message or "Unsupported news website domain",
                                      timestamp, CommentStatus.UNSUPPORTED))
                continue
            identity = ArticleIdentity.from_url(url)
            duplicate = self._duplicate(identity, (*verified_sources, ("within-run", seen)), "pre-navigation", timestamp)
            if duplicate:
                report(position, duplicate)
                continue
            seen.add(IdentityRecord(identity))
            eligible.append((position, url, adapter, timestamp))

        if preflight_callback:
            preflight_callback(len(urls), valid, len(eligible), list(results.values()))
        if not eligible:
            return [results[index] for index in sorted(results)]

        comment_limit = self.config.max_comments_per_article if max_comments is None else max_comments
        limit = self.config.max_articles if max_articles is None else max_articles
        delay = self.config.inter_article_delay if inter_article_delay is None else inter_article_delay
        timeout = self.config.navigation_timeout_ms if navigation_timeout_ms is None else navigation_timeout_ms
        attempt_budget = min(len(eligible), max(0, limit * 2)) if limit is not None else len(eligible)
        owned = browser_manager is None
        browser = browser_manager
        attempts = slots = 0
        try:
            for position, url, adapter, timestamp in eligible:
                if cancel_event is not None and cancel_event.is_set():
                    report(position, skip(url, "Collection cancelled.", timestamp))
                    continue
                if limit is not None and slots >= limit:
                    report(position, skip(url, f"Batch article collection limit reached ({limit} articles)", timestamp))
                    continue
                if attempts >= attempt_budget:
                    report(position, skip(url, f"Browser attempt limit reached ({attempt_budget} attempts)", timestamp))
                    continue
                if attempts and delay > 0:
                    if cancel_event is not None:
                        if cancel_event.wait(delay):
                            report(position, skip(url, "Collection cancelled.", timestamp))
                            continue
                    else:
                        time.sleep(delay)
                if browser is None:
                    browser = self.browser_factory(headless=True, navigation_timeout_ms=timeout,
                                                   request_delay_ms=self.config.request_delay_ms)
                    browser.__enter__()
                attempts += 1
                if adapter is None:
                    # Kept solely for callers that inject archived adapters and explicitly opt in.
                    fetch_result = browser.fetch_page(url)
                    if not fetch_result.success:
                        status = CommentStatus.BLOCKED if fetch_result.error_type == "BLOCKED" else CommentStatus.UNKNOWN
                        result = skip(url, fetch_result.error_message or "Civic navigation failed", timestamp, status)
                    else:
                        _, claimed = self.router.route_by_html(url, fetch_result.html or "")
                        result = self._extract_with_preloaded_html(
                            url, claimed, fetch_result, comment_limit, topic_query, timestamp,
                        ) if claimed else skip(url, "Unsupported domain or civic platform", timestamp, CommentStatus.UNSUPPORTED)
                elif platform_for_url(url) is None and self.allow_civic_fallback:
                    fetch_result = adapter.load(url, browser_manager=browser)
                    result = self._extract_with_preloaded_html(
                        url, adapter, fetch_result, comment_limit, topic_query, timestamp,
                    ) if fetch_result.success else skip(url, fetch_result.error_message or "Navigation failed", timestamp)
                else:
                    result = self._collect_single(
                        url, adapter, browser, comment_limit, topic_query, timestamp,
                        post_load_sources, extracted, cancel_event, (input_provenance or {}).get(url),
                    )
                if not result.duplicate_source:
                    slots += 1
                report(position, result)
        finally:
            if owned and browser is not None:
                browser.__exit__(None, None, None)
        return [results[index] for index in sorted(results)]

    @staticmethod
    def _extract_with_preloaded_html(
        clean_url: str,
        adapter: Any,
        fetch_result: Any,
        max_comments: int,
        topic_query: Optional[str],
        timestamp: str
    ) -> ExtractionResult:
        """
        Executes adapter extraction using already-fetched HTML — guarantees zero duplicate network fetches.
        """
        try:
            return adapter.extract(clean_url, html=fetch_result.html, topic_query=topic_query)
        except Exception as e:
            return ExtractionResult(
                requested_url=clean_url,
                success=False,
                comments_status=CommentStatus.EXTRACTION_ERROR,
                error_message=f"Unhandled collection error: {str(e)}",
                diagnostic_notes=[f"Exception raised during fallback collection: {str(e)}"],
                retrieved_at=timestamp
            )

    @staticmethod
    def _collect_single(
        clean_url: str,
        adapter: Any,
        browser_manager: BrowserManager,
        max_comments: int,
        topic_query: Optional[str],
        timestamp: str, duplicate_sources=(), extracted_index=None, cancel_event=None, input_provenance=None
    ) -> ExtractionResult:
        """
        Executes article loading, metadata extraction, body extraction, and comment extraction
        for a single URL with error isolation.
        """
        try:
            from src.integrations.supabase.mapper import SupabaseMapper

            options = {"cancel_event": cancel_event} if isinstance(adapter, MSNAdapter) and cancel_event is not None else {}
            fetch_result = adapter.load_article(clean_url, browser_manager=browser_manager, **options)
            if not fetch_result.success:
                return ExtractionResult(
                    requested_url=clean_url, success=False,
                    comments_status=CommentStatus.BLOCKED if fetch_result.error_type in (
                        "ACCESS_DENIED", "CAPTCHA_DETECTED") else CommentStatus.UNKNOWN,
                    error_message=fetch_result.error_message or "Failed to load page content",
                    diagnostic_notes=[f"Fetch error: {fetch_result.error_type} - {fetch_result.error_message}"],
                    retrieved_at=fetch_result.retrieved_at or timestamp, fetch_error_type=fetch_result.error_type,
                )
            if cancel_event is not None and cancel_event.is_set():
                return ExtractionResult(requested_url=clean_url, success=False,
                                        error_message="Collection cancelled after navigation.", retrieved_at=timestamp)

            final_url = fetch_result.final_url
            platform = platform_for_url(clean_url)
            edition_changed = msn_identity_changed(clean_url, final_url)
            if not final_url or not platform or platform_for_url(final_url) != platform or edition_changed:
                return ExtractionResult(
                    requested_url=clean_url, success=False, comments_status=CommentStatus.UNSUPPORTED,
                    error_message=("MSN redirect changed the verified article ID or edition" if edition_changed
                                   else "Unsupported or cross-platform article redirect"),
                    diagnostic_notes=[f"Resolved URL: {final_url or 'missing'}"], retrieved_at=timestamp,
                    fetch_error_type="UNSUPPORTED_REDIRECT", exclusion_stage="after-navigation",
                )

            metadata = adapter.extract_metadata(fetch_result.html, fallback_url=final_url)
            identity_args = dict(final_url=final_url, canonical_url=metadata.canonical_url, html=fetch_result.html)
            identity = ArticleIdentity.from_url(clean_url, **identity_args)
            duplicate = BatchCollector._duplicate(identity, duplicate_sources, "after-navigation", timestamp)
            if duplicate:
                return duplicate

            body_result = adapter.extract_article_body(fetch_result.html)
            content_hash = SupabaseMapper.compute_content_hash(body_result.text)
            if not body_result.success or not content_hash:
                return ExtractionResult(
                    requested_url=clean_url, success=False, comments_status=CommentStatus.NOT_LOADED,
                    error_message="No usable article body extracted; eligible for retry",
                    retrieved_at=timestamp, fetch_error_type="INCOMPLETE_ARTICLE",
                )
            identity = ArticleIdentity.from_url(clean_url, include_article_container=True, **identity_args)
            duplicate = BatchCollector._duplicate(identity, duplicate_sources, "before-comments", timestamp)
            if duplicate:
                return duplicate
            if cancel_event is not None and cancel_event.is_set():
                return ExtractionResult(requested_url=clean_url, success=False,
                                        error_message="Collection cancelled before comments.", retrieved_at=timestamp)

            notes = [*fetch_result.diagnostic_notes, *metadata.diagnostic_notes]
            for _, index in duplicate_sources:
                if index.hash_matches(content_hash):
                    notes.append("Exact content hash is shared by another identity. Preserved locally; check upload eligibility.")
                    break
            if metadata.title and any(index.title_matches(metadata.title) for _, index in duplicate_sources):
                notes.append("Possible title collision with a different article identity.")
            comment_result = adapter.extract_comments(
                url=final_url, html=fetch_result.html, browser_manager=browser_manager, max_comments=max_comments,
            )

            origin = input_provenance or InputProvenance(origin="manual")
            article = Article(
                platform=adapter.platform_name,
                source_adapter=adapter.adapter_name,
                requested_url=clean_url,
                resolved_url=final_url,
                platform_article_key=identity.platform_key,
                canonical_url=metadata.canonical_url or final_url,
                original_publisher=metadata.original_publisher,
                title=metadata.title,
                author=metadata.author,
                publication_datetime=metadata.publication_datetime,
                updated_datetime=metadata.updated_datetime,
                article_text=body_result.text,
                language=metadata.language,
                topic_query=topic_query,
                input_provenance=origin,
                keyword=origin.keyword,
                source_type="News",
                retrieved_at=fetch_result.retrieved_at or timestamp,
                comments_status=comment_result.status,
                comment_count_reported=comment_result.reported_count,
                comments_collected=comment_result.extracted_count,
                extraction_method=body_result.extraction_method,
                diagnostic_notes=[*comment_result.diagnostic_notes, *notes],
                comments=comment_result.comments
            )

            if extracted_index is not None:
                extracted_index.add(IdentityRecord(identity, title=article.title, content_hash=content_hash))
            return ExtractionResult(
                requested_url=clean_url,
                success=True,
                article=article,
                comments_status=comment_result.status,
                diagnostic_notes=article.diagnostic_notes,
                retrieved_at=fetch_result.retrieved_at or timestamp
            )

        except Exception as e:
            return ExtractionResult(
                requested_url=clean_url,
                success=False,
                comments_status=CommentStatus.EXTRACTION_ERROR,
                error_message=f"Unhandled collection error: {str(e)}",
                diagnostic_notes=[f"Exception raised during collection: {str(e)}"],
                retrieved_at=timestamp
            )
