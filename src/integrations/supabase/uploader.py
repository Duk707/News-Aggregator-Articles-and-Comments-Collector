"""
Direct Supabase Uploader & Dry-Run Analyzer (Step 29).
Executes pre-upload read-only dry runs and performs transactional uploads from previewed SupabaseStagingDataset
into public.articles and public.comments tables.
"""
from hashlib import sha256
from typing import Dict, List, Optional

from src.collectors.identity import ArticleIdentity, IdentityIndex, IdentityRecord
from src.integrations.supabase.url_checker import SupabaseUrlChecker
from pydantic import BaseModel, Field

from src.integrations.supabase.models import SupabaseStagingDataset
from src.integrations.supabase.client import SupabaseClient


class UploadRecordResult(BaseModel):
    """Result status for individual article or comment insertion."""
    record_type: str  # "article" or "comment"
    staging_id: int
    real_id: Optional[int] = None
    status: str  # "inserted", "linked", "failed", "blocked", "skipped", "unknown"
    notes: str = ""
    message: str = ""


class UploadDryRunResult(BaseModel):
    """Result container for read-only pre-upload dry run analysis."""
    connectivity_ok: bool = False
    api_key_valid: bool = False
    read_access_ok: bool = False
    active_role: str = "anon"
    write_access_note: str = "Write permission not yet verified by a real INSERT (manual live-write test required)"
    
    article_case_a_inserts: int = 0
    article_case_b_links: int = 0
    article_case_c_warnings: int = 0
    article_case_d_blocks: int = 0
    comment_duplicate_warnings: int = 0

    article_cases: Dict[int, str] = Field(default_factory=dict)
    article_matched_ids: Dict[int, int] = Field(default_factory=dict)
    article_conflict_messages: Dict[int, str] = Field(default_factory=dict)

    snapshot_status: str = "unavailable"
    snapshot_records_examined: int = 0
    binding: Optional[str] = Field(default=None, exclude=True, repr=False)

    can_proceed: bool = False
    error_message: str = ""

    @property
    def read_access_verified(self) -> bool:
        """Returns True if connectivity, API key validity, and read access are all verified."""
        return self.connectivity_ok and self.api_key_valid and self.read_access_ok


class UploadExecutionSummary(BaseModel):
    """Comprehensive summary report for Supabase upload execution."""
    total_articles_staged: int = 0
    articles_inserted: int = 0
    articles_linked: int = 0
    articles_failed: int = 0
    articles_blocked: int = 0
    articles_unknown: int = 0

    total_comments_staged: int = 0
    comments_inserted: int = 0
    comments_failed: int = 0
    comments_skipped: int = 0
    comments_unknown: int = 0

    unknown_outcomes: int = 0

    article_results: List[UploadRecordResult] = Field(default_factory=list)
    comment_results: List[UploadRecordResult] = Field(default_factory=list)

    staging_article_id_map: Dict[int, int] = Field(default_factory=dict)  # staging_id -> real_id
    staging_comment_id_map: Dict[int, int] = Field(default_factory=dict)  # staging_id -> real_id

    logs: List[str] = Field(default_factory=list)

    @property
    def success(self) -> bool:
        """Returns True if zero articles/comments failed and zero unknown outcomes occurred."""
        return self.articles_failed == 0 and self.comments_failed == 0 and self.unknown_outcomes == 0 and self.articles_blocked == 0 and self.comments_skipped == 0

    def format_summary_text(self) -> str:
        """Formats human-readable summary text report."""
        lines = [
            "==================================================",
            "        SUPABASE DIRECT UPLOAD SUMMARY REPORT      ",
            "==================================================",
            f"Overall Status: {'SUCCESS' if self.success else 'COMPLETED WITH ISSUES / WARNINGS'}",
            "",
            "--- Articles Summary ---",
            f"  Staged:    {self.total_articles_staged}",
            f"  Inserted:  {self.articles_inserted}",
            f"  Linked:    {self.articles_linked} (existing DB articles matched)",
            f"  Failed:    {self.articles_failed}",
            f"  Blocked:   {self.articles_blocked} (identity or hash conflicts)",
            f"  Unknown:   {self.articles_unknown}",
            "",
            "--- Comments Summary ---",
            f"  Staged:    {self.total_comments_staged}",
            f"  Inserted:  {self.comments_inserted}",
            f"  Failed:    {self.comments_failed}",
            f"  Skipped:   {self.comments_skipped} (article pre-existed or parent was not verified)",
            f"  Unknown:   {self.comments_unknown}",
            "",
            f"Total Unknown Outcomes: {self.unknown_outcomes}",
            "=================================================="
        ]
        return "\n".join(lines)


class SupabaseUploader:
    """Read-only preflight and guarded article/comment insertion."""

    def __init__(self, client: SupabaseClient):
        self.client = client

    def _binding(self, dataset):
        config = self.client.config
        connection = (config.supabase_url.strip().rstrip("/"), config.supabase_anon_key, self.client.auth_token)
        return sha256((repr(connection) + dataset.model_dump_json()).encode("utf-8")).hexdigest()

    @staticmethod
    def _classify(identity, content_hash, index):
        if identity.platform is None:
            return "Case D", None, "Article URL is outside Yahoo/MSN scope."
        matched = index.matches(identity)
        hashes = index.hash_matches(content_hash)
        if len(matched) > 1:
            return "Case D", None, "Identity matches multiple database records."
        if matched:
            hit = matched[0]
            record = hit.record
            if record.identity.platform != identity.platform or (
                identity.platform_key and record.identity.platform_key
                and identity.platform_key != record.identity.platform_key
            ):
                return "Case D", None, "Matching evidence disagrees on the platform or edition."
            if any(other.id != record.id for other in hashes):
                ids = ", ".join(str(other.id) for other in hashes if other.id != record.id)
                return "Case D", None, f"Identity matches ID {record.id}, but the hash also matches ID(s) {ids}."
            if not content_hash or content_hash != record.content_hash:
                return "Case C", None, f"{hit.reason} matches ID {record.id}; content differs or could not be verified."
            return "Case B", record.id, f"{hit.reason} and hash match ID {record.id}."
        if hashes:
            ids = ", ".join(str(record.id) for record in hashes)
            return "Case D", None, f"Global content hash belongs to another article (ID(s) {ids})."
        return "Case A", None, ""

    @staticmethod
    def _identity(row, source):
        if source is not None:
            observed = ArticleIdentity.from_article(source)
            if row.url in observed.urls and observed.platform:
                return observed
        return ArticleIdentity.from_url(row.url)

    def run_dry_run(self, dataset: SupabaseStagingDataset, *, cancel_event=None) -> UploadDryRunResult:
        result = UploadDryRunResult(active_role="authenticated" if self.client.is_authenticated() else "anon")
        snapshot = SupabaseUrlChecker(self.client).fetch_accessible_snapshot(cancel_event=cancel_event)
        result.snapshot_status = snapshot.status.value
        result.snapshot_records_examined = snapshot.total_records_read
        if not snapshot.is_verified_accessible:
            result.connectivity_ok = snapshot.status.value == "auth_error"
            result.error_message = snapshot.error_message
            return result
        result.connectivity_ok = result.api_key_valid = result.read_access_ok = True
        result.binding = self._binding(dataset)
        if dataset.validation_errors:
            result.error_message = "Resolve staging validation errors before upload."
            return result

        staged = IdentityIndex()
        for position, row in enumerate(dataset.articles):
            source = dataset.source_articles[position] if position < len(dataset.source_articles) else None
            identity = self._identity(row, source)
            case, match_id, detail = self._classify(identity, row.content_hash, snapshot.identity_index)
            if case == "Case A":
                staged_case, _, staged_detail = self._classify(identity, row.content_hash, staged)
                if staged_case != "Case A":
                    case, detail = "Case D", f"Conflicts with another staged article. {staged_detail}"
                else:
                    staged.add(IdentityRecord(identity, row.id, row.title, row.content_hash))
            titles = snapshot.identity_index.title_matches(row.title)
            if titles and case == "Case A":
                ids = ", ".join(str(record.id) for record in titles)
                detail = f"Possible title collision with ID(s) {ids}; title alone does not block insertion."
            result.article_cases[row.id] = case
            if detail:
                result.article_conflict_messages[row.id] = detail
            if match_id is not None:
                result.article_matched_ids[row.id] = match_id
            if case == "Case A":
                result.article_case_a_inserts += 1
            elif case == "Case B":
                result.article_case_b_links += 1
            elif case == "Case C":
                result.article_case_c_warnings += 1
            else:
                result.article_case_d_blocks += 1

        result.can_proceed = bool(result.article_case_a_inserts)
        return result

    def is_current(self, dataset, dry_run):
        return dry_run is not None and dry_run.binding == self._binding(dataset)

    def upload_ready_subset(self, dataset, dry_run):
        if not self.is_current(dataset, dry_run) or not dry_run.read_access_verified:
            raise ValueError("Run a complete dry run for this dataset and connection first.")
        ids = {id_ for id_, case in dry_run.article_cases.items() if case == "Case A"}
        return SupabaseStagingDataset(
            articles=[row for row in dataset.articles if row.id in ids],
            comments=[row for row in dataset.comments if row.article_id in ids],
        )

    @staticmethod
    def _returned_id(data):
        if isinstance(data, list) and len(data) == 1:
            data = data[0]
        if isinstance(data, dict) and type(data.get("id")) is int and data["id"] > 0:
            return data["id"]
        return None

    @staticmethod
    def _report_article(summary, staged_id, status, detail, real_id=None):
        counters = {"inserted": "articles_inserted", "linked": "articles_linked",
                    "blocked": "articles_blocked", "failed": "articles_failed", "unknown": "articles_unknown"}
        counter = counters[status]
        setattr(summary, counter, getattr(summary, counter) + 1)
        if status == "unknown":
            summary.unknown_outcomes += 1
        summary.article_results.append(UploadRecordResult(
            record_type="article", staging_id=staged_id, real_id=real_id, status=status, notes=detail,
        ))

    def execute_upload(self, dataset, dry_run_result=None, progress_callback=None):
        summary = UploadExecutionSummary(total_articles_staged=len(dataset.articles),
                                         total_comments_staged=len(dataset.comments))
        if dry_run_result is None:
            dry_run_result = self.run_dry_run(dataset)
        if not self.is_current(dataset, dry_run_result) or not dry_run_result.read_access_verified:
            summary.logs.append("Upload blocked: complete a new dry run for this dataset and connection.")
            summary.articles_blocked = len(dataset.articles)
            summary.comments_skipped = len(dataset.comments)
            return summary

        current = self.run_dry_run(dataset)
        if not current.read_access_verified or current.error_message:
            summary.logs.append(current.error_message or "Fresh database verification failed.")
            summary.articles_blocked = len(dataset.articles)
            summary.comments_skipped = len(dataset.comments)
            return summary

        for position, row in enumerate(dataset.articles):
            prior = dry_run_result.article_cases.get(row.id)
            case = current.article_cases.get(row.id)
            detail = current.article_conflict_messages.get(row.id, "")
            if case == "Case B" and (prior == "Case A" or (
                prior == "Case B" and current.article_matched_ids.get(row.id) == dry_run_result.article_matched_ids.get(row.id)
            )):
                self._report_article(summary, row.id, "linked", detail, current.article_matched_ids.get(row.id))
                continue
            if prior != "Case A" or case != "Case A":
                self._report_article(summary, row.id, "blocked", detail or "Article was not approved for insert.")
                continue

            try:
                payload = row.model_dump(exclude={"id"}, exclude_none=True)
                if row.source_type == "News":
                    # Keep missing keywords and publication dates explicitly NULL on new collection rows.
                    payload.update(keyword=row.keyword, published_date=row.published_date)
                status, data = self.client.post("articles", payload, prefer_return=True)
            except Exception:
                status, data = None, None
            real_id = self._returned_id(data) if status == 201 else None
            if real_id is not None and real_id not in summary.staging_article_id_map.values():
                summary.staging_article_id_map[row.id] = real_id
                self._report_article(summary, row.id, "inserted", "Insert returned a new database ID.", real_id)
            elif status in (None, 201, 408, 409, 429) or (status is not None and status >= 500):
                snapshot = SupabaseUrlChecker(self.client).fetch_accessible_snapshot()
                source = dataset.source_articles[position] if position < len(dataset.source_articles) else None
                if snapshot.is_verified_accessible:
                    identity = self._identity(row, source)
                    outcome, existing, evidence = self._classify(identity, row.content_hash, snapshot.identity_index)
                    if outcome == "Case B":
                        self._report_article(summary, row.id, "linked",
                                             f"{evidence} Insert attribution unconfirmed; comments withheld.", existing)
                        continue
                    if outcome in ("Case C", "Case D") or status == 409:
                        self._report_article(summary, row.id, "blocked", evidence or "Unique constraint conflict.")
                        continue
                self._report_article(summary, row.id, "unknown", "Article insert could not be verified; comments withheld.")
            else:
                self._report_article(summary, row.id, "failed", f"Article insert rejected (HTTP {status}).")
            if progress_callback:
                progress_callback(position + 1, len(dataset.articles))

        self._upload_comments(dataset.comments, summary)
        return summary

    def _upload_comments(self, comments, summary):
        by_id = {row.id: row for row in comments}
        pending = list(comments)
        while pending:
            pending_ids = {row.id for row in pending}
            ready = [row for row in pending if row.parent_comment_id not in pending_ids]
            if not ready:
                for row in pending:
                    self._comment_result(summary, row.id, "skipped", "Cyclic reply parent chain.")
                return
            for row in ready:
                real_article_id = summary.staging_article_id_map.get(row.article_id)
                if real_article_id is None:
                    self._comment_result(summary, row.id, "skipped", "Article was not confirmed inserted by this operation.")
                    continue
                parent_id = None
                if row.parent_comment_id is not None:
                    parent = by_id.get(row.parent_comment_id)
                    parent_id = summary.staging_comment_id_map.get(row.parent_comment_id)
                    if parent is None or parent.article_id != row.article_id or parent_id is None:
                        self._comment_result(summary, row.id, "skipped", "Parent comment was not confirmed on this article.")
                        continue
                payload = row.model_dump(exclude={"id"}, exclude_none=True)
                payload.update(article_id=real_article_id, parent_comment_id=parent_id)
                try:
                    status, data = self.client.post("comments", payload, prefer_return=True)
                except Exception:
                    status, data = None, None
                real_id = self._returned_id(data) if status == 201 else None
                if real_id is not None and real_id not in summary.staging_comment_id_map.values():
                    summary.staging_comment_id_map[row.id] = real_id
                    self._comment_result(summary, row.id, "inserted", "Comment insert confirmed.", real_id)
                elif status in (None, 201, 408, 429) or (status is not None and status >= 500):
                    self._comment_result(summary, row.id, "unknown", "Comment insert could not be verified.")
                else:
                    self._comment_result(summary, row.id, "failed", f"Comment insert rejected (HTTP {status}).")
            ready_ids = {row.id for row in ready}
            pending = [row for row in pending if row.id not in ready_ids]

    @staticmethod
    def _comment_result(summary, id_, status, detail, real_id=None):
        counter = f"comments_{status}"
        setattr(summary, counter, getattr(summary, counter) + 1)
        if status == "unknown":
            summary.unknown_outcomes += 1
        summary.comment_results.append(UploadRecordResult(
            record_type="comment", staging_id=id_, real_id=real_id, status=status, notes=detail,
        ))
