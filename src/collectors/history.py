"""Persistent local identity history backed by successfully saved research exports."""

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from uuid import uuid4

from src.collectors.identity import ArticleIdentity, IdentityIndex, IdentityRecord
from src.export import CSVExporter, JSONExporter
from src.integrations.supabase.mapper import SupabaseMapper
from src.models.comment_status import CommentStatus


_FINISHED_COMMENTS = {CommentStatus.AVAILABLE, CommentStatus.NONE_PRESENT, CommentStatus.DISABLED}


def export_collection(articles, output_root):
    """Publish the three standard files together under a fresh run directory."""
    if not articles:
        return {}
    runs = Path(output_root).resolve() / "runs"
    runs.mkdir(parents=True, exist_ok=True)
    run = runs / f"{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-{uuid4().hex[:10]}"
    with TemporaryDirectory(prefix=".pending-", dir=runs) as staging:
        staging = Path(staging)
        JSONExporter.export_batch(articles, output_path=str(staging / "articles.json"))
        CSVExporter.export(articles, output_dir=str(staging))
        staging.rename(run)
    return {"json": str(run / "articles.json"), "articles_csv": str(run / "articles.csv"),
            "comments_csv": str(run / "comments.csv")}


class CollectionHistory:
    VERSION = 1

    def __init__(self, output_root):
        self.root = Path(output_root).resolve()
        self.path = self.root / "collection_history.json"
        self.warnings = []

    @staticmethod
    def _comment_state(article):
        if article.comments_status not in _FINISHED_COMMENTS:
            return "incomplete"
        if (article.comments_status == CommentStatus.AVAILABLE
                and article.comment_count_reported is not None
                and article.comments_collected < article.comment_count_reported):
            return "incomplete"
        return "complete"

    @staticmethod
    def _record(article, export):
        return {
            "url": article.requested_url, "retrieved_at": article.retrieved_at, "article": "successful",
            "export": export, "comments": CollectionHistory._comment_state(article),
            "database": "unknown",
        }

    def _read(self):
        if not self.path.exists():
            return []
        try:
            document = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(document, dict) or document.get("version") != self.VERSION:
                raise ValueError
            rows = document["records"]
            if not isinstance(rows, list) or any(
                not isinstance(row, dict) or not isinstance(row.get("url"), str)
                or not isinstance(row.get("retrieved_at"), str)
                or (row.get("export") is not None and not isinstance(row["export"], str))
                for row in rows
            ):
                raise ValueError
            return rows
        except (OSError, ValueError, KeyError):
            raise ValueError("Local collection history is unreadable or has an unsupported version. Original history preserved.") from None

    def _articles(self, path):
        try:
            return JSONExporter.load_batch(str(path))
        except (OSError, ValueError, TypeError):
            self.warnings.append(f"Could not validate local export {path.name} in {path.parent.name}.")
            return []

    def _seed(self, rows):
        indexed = {row.get("export") for row in rows}
        paths = [self.root / "articles.json", *sorted(self.root.glob("runs/*/articles.json"))]
        for path in paths:
            relative = path.relative_to(self.root).as_posix()
            if relative in indexed or not path.is_file() or path.parent.name.startswith(".pending-"):
                continue
            rows.extend(self._record(article, relative) for article in self._articles(path)
                        if article.article_text and article.article_text.strip())
        return rows

    def index(self, *, retry_incomplete=False):
        """Use only history with a still-readable article export."""
        index = IdentityIndex()
        try:
            rows = self._read()
        except ValueError as exc:
            self.warnings.append(str(exc))
            rows = []
        exports = {}
        for row in self._seed(rows):
            if row.get("article") != "successful" or not row.get("export"):
                continue
            if retry_incomplete and row.get("comments") != "complete":
                continue
            export = row["export"]
            if export not in exports:
                path = (self.root / export).resolve()
                if not path.is_relative_to(self.root) or not path.is_file():
                    self.warnings.append(f"Local export missing: {Path(export).name}. Its entries remain retryable.")
                    exports[export] = {}
                else:
                    exports[export] = {(article.requested_url, article.retrieved_at): article
                                       for article in self._articles(path)}
            article = exports[export].get((row["url"], row["retrieved_at"]))
            if article and article.article_text and article.article_text.strip():
                identity = ArticleIdentity.from_article(article)
                if identity.platform == article.platform:
                    index.add(IdentityRecord(identity, title=article.title,
                                             content_hash=SupabaseMapper.compute_content_hash(article.article_text)))
            elif exports[export]:
                self.warnings.append("A history entry no longer matches its saved article. It remains retryable.")
        return index

    @contextmanager
    def _edit(self):
        self.root.mkdir(parents=True, exist_ok=True)
        lock = self.path.with_suffix(".lock")
        try:
            with lock.open("x", encoding="utf-8"):
                pass
        except FileExistsError:
            raise ValueError("Local history is locked by another writer or an interrupted run.") from None
        temporary = None
        try:
            rows = self._seed(self._read())
            yield rows
            with NamedTemporaryFile("w", encoding="utf-8", dir=self.root, delete=False) as stream:
                temporary = Path(stream.name)
                json.dump({"version": self.VERSION, "records": rows}, stream, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
            lock.unlink(missing_ok=True)

    def record_collection(self, results, output_files):
        export = output_files.get("json")
        if export:
            path = Path(export).resolve()
            if not path.is_file():
                raise ValueError("The run's article export was not saved. History was not updated.")
            export = path.relative_to(self.root).as_posix()
        with self._edit() as rows:
            known = {(row["url"], row["retrieved_at"], row.get("export")) for row in rows}
            for item in results:
                if item.success and item.article and export:
                    article = item.article
                    if (article.requested_url, article.retrieved_at, export) not in known:
                        rows.append(self._record(article, export))
                elif item.fetch_error_type and item.fetch_error_type != "UNSUPPORTED_REDIRECT":
                    rows.append({"url": item.requested_url, "retrieved_at": item.retrieved_at,
                                 "article": "failed", "export": None, "comments": "unknown",
                                 "database": "unknown"})

    def record_upload(self, export, dataset, summary):
        if not export:
            return
        relative = Path(export).resolve().relative_to(self.root).as_posix()
        confirmed = {record.staging_id: record.real_id for record in summary.article_results
                     if record.status in ("inserted", "linked") and record.real_id is not None}
        by_url = {article.url: confirmed[article.id] for article in dataset.articles if article.id in confirmed}
        if not by_url:
            return
        with self._edit() as rows:
            for row in rows:
                if row.get("export") == relative and row["url"] in by_url:
                    row["database"] = "confirmed_present"
                    row["database_id"] = by_url[row["url"]]
