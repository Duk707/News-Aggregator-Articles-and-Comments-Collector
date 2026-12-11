"""
src/integrations/supabase/url_checker.py

Read-only Supabase article URL duplicate checking component (Gate 3B.1).
Retrieves all accessible article URLs from `public.articles` using keyset pagination
and provides efficient in-memory duplicate lookup against discovered candidate URLs.

RLS VISIBILITY NOTICE:
Row-Level Security (RLS) policies in PostgreSQL/Supabase restrict row visibility
based on the active client role (e.g. anon vs authenticated). Keyset pagination
reliably retrieves all records VISIBLE to the active client role. It cannot guarantee
the absence of records hidden by RLS policies.
"""

from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, List, Optional, Set, Tuple
from src.collectors.identity import ArticleIdentity, IdentityIndex, IdentityRecord, canonicalize_url_key
from src.integrations.supabase.client import SupabaseClient


@dataclass
class StoredUrlRecord:
    """Metadata representing an existing article URL retrieved from public.articles."""
    id: int
    original_url: str
    normalized_key: str


class UrlRetrievalStatus(str, Enum):
    """Categorized status for Supabase URL snapshot retrieval."""
    CANCELLED = "cancelled"
    COMPLETE = "complete"                       # All RLS-accessible records retrieved
    EMPTY = "empty"                             # Table is empty (0 accessible records)
    AUTH_ERROR = "auth_error"                   # HTTP 401 or 403 access denied
    HTTP_ERROR = "http_error"                   # Other HTTP error (e.g. 500)
    NETWORK_ERROR = "network_error"             # Connection error, timeout, or DNS failure
    MALFORMED_RESPONSE = "malformed_response"   # Response was not valid JSON list of dicts
    INCOMPLETE_PAGINATION = "incomplete_pagination"  # Safety limit hit or cursor non-advancing


@dataclass
class UrlCheckerSnapshot:
    """
    Immutable in-memory snapshot of accessible article URLs and retrieval diagnostics.
    """
    status: UrlRetrievalStatus
    total_records_read: int = 0
    valid_urls_loaded: int = 0
    null_or_empty_urls_skipped: int = 0
    pages_fetched: int = 0
    error_message: Optional[str] = None
    rls_limitation_notice: str = (
        "Comparison is verified against all RLS-visible records accessible to the current database role. "
        "It cannot guarantee absence of records hidden by Row-Level Security policies."
    )
    records_by_key: Dict[str, StoredUrlRecord] = field(default_factory=dict)
    identity_index: IdentityIndex = field(default_factory=IdentityIndex)

    def identity_matches(self, identity):
        return self.identity_index.matches(identity)

    @property
    def is_verified_accessible(self) -> bool:
        """True if and only if retrieval succeeded completely across all accessible records."""
        return self.status in (UrlRetrievalStatus.COMPLETE, UrlRetrievalStatus.EMPTY)

    def is_duplicate(self, candidate_url: str) -> bool:
        """
        Returns True if candidate_url matches any existing URL in this accessible snapshot.
        Returns False if candidate_url is empty, invalid, or absent from the snapshot.
        """
        key = canonicalize_url_key(candidate_url)
        if not key:
            return False
        return key in self.records_by_key

    def get_match(self, candidate_url: str) -> Optional[StoredUrlRecord]:
        """
        Returns the StoredUrlRecord matching candidate_url, or None if no match found.
        """
        key = canonicalize_url_key(candidate_url)
        if not key:
            return None
        return self.records_by_key.get(key)


class SupabaseUrlChecker:
    """
    Read-only service for retrieving existing article URLs from Supabase public.articles.
    Uses keyset pagination (id > last_seen_id) to efficiently and deterministically stream
    all accessible records without offset instability or local disk caching.
    """

    TABLE_NAME = "articles"
    DEFAULT_PAGE_SIZE = 1000
    DEFAULT_MAX_PAGES = 100  # Defensive safety cap (allows up to 100,000 records)

    def __init__(
        self,
        client: SupabaseClient,
        page_size: int = DEFAULT_PAGE_SIZE,
        max_pages: int = DEFAULT_MAX_PAGES
    ):
        self.client = client
        self.page_size = max(1, page_size)
        self.max_pages = max(1, max_pages)

    def fetch_accessible_snapshot(self, *, cancel_event=None) -> UrlCheckerSnapshot:
        """
        Streams all RLS-accessible article records from Supabase public.articles
        using keyset pagination (id > last_seen_id ordered by id.asc).
        
        Returns a UrlCheckerSnapshot containing the in-memory lookup set and diagnostic status.
        Never executes write operations (INSERT, UPDATE, DELETE).
        """
        cursor = None
        snapshot = UrlCheckerSnapshot(status=UrlRetrievalStatus.INCOMPLETE_PAGINATION)

        def finish(status, message=None):
            snapshot.status = status
            snapshot.error_message = message
            return snapshot

        while True:
            if cancel_event is not None and cancel_event.is_set():
                return finish(UrlRetrievalStatus.CANCELLED, "Supabase verification cancelled.")
            params = {"select": "id,url,title,content_hash", "order": "id.asc", "limit": str(self.page_size)}
            if cursor is not None:
                params["id"] = f"gt.{cursor}"
            try:
                status, rows = self.client.get(self.TABLE_NAME, params=params)
            except Exception as exc:
                return finish(UrlRetrievalStatus.NETWORK_ERROR,
                              f"Network exception reading Supabase metadata ({type(exc).__name__}).")
            if cancel_event is not None and cancel_event.is_set():
                return finish(UrlRetrievalStatus.CANCELLED, "Supabase verification cancelled.")
            if status in (401, 403):
                return finish(UrlRetrievalStatus.AUTH_ERROR, f"Access denied for Supabase SELECT (HTTP {status}).")
            if status != 200:
                return finish(UrlRetrievalStatus.HTTP_ERROR, f"Supabase metadata read failed (HTTP {status}).")
            if not isinstance(rows, list):
                return finish(UrlRetrievalStatus.MALFORMED_RESPONSE, "Expected a list of article metadata rows.")
            if not rows:
                result = UrlRetrievalStatus.COMPLETE if snapshot.total_records_read else UrlRetrievalStatus.EMPTY
                return finish(result)
            if snapshot.pages_fetched >= self.max_pages:
                return finish(UrlRetrievalStatus.INCOMPLETE_PAGINATION,
                              f"Reached safety limit of {snapshot.pages_fetched} pages before an empty page.")

            for row in rows:
                fields = ("url", "title", "content_hash")
                if not isinstance(row, dict) or type(row.get("id")) is not int:
                    return finish(UrlRetrievalStatus.MALFORMED_RESPONSE, "Expected an integer article ID.")
                for name in fields:
                    if name not in row:
                        return finish(UrlRetrievalStatus.MALFORMED_RESPONSE, f"Missing explicitly requested '{name}' field.")
                    if row[name] is not None and not isinstance(row[name], str):
                        return finish(UrlRetrievalStatus.MALFORMED_RESPONSE, f"Expected string or null for '{name}'.")
                record_id = row["id"]
                if cursor is not None and record_id <= cursor:
                    return finish(UrlRetrievalStatus.INCOMPLETE_PAGINATION,
                                  f"Article cursor failed to advance (ID {record_id}).")

                cursor = record_id
                snapshot.total_records_read += 1
                url = (row["url"] or "").strip()
                snapshot.identity_index.add(IdentityRecord(
                    ArticleIdentity.from_url(url), record_id, row["title"], row["content_hash"]))
                key = canonicalize_url_key(url)
                if key:
                    snapshot.records_by_key.setdefault(key, StoredUrlRecord(record_id, url, key))
                    snapshot.valid_urls_loaded = len(snapshot.records_by_key)
                else:
                    snapshot.null_or_empty_urls_skipped += 1
            snapshot.pages_fetched += 1
