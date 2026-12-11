import csv
import json
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from src.collectors.history import CollectionHistory, export_collection
from src.collectors.identity import ArticleIdentity
from src.integrations.supabase import SupabaseClientConfig, SupabaseMapper, SupabaseUploader
from src.models.article import Article
from src.models.comment import Comment
from src.models.comment_status import CommentStatus
from src.models.extraction import ExtractionResult


NOW = "2026-12-05T00:00:00Z"
YAHOO = "https://news.yahoo.com/story.html"
MSN = "https://www.msn.com/en-us/news/other/title/ar-AA1WCoGY"


def article(url=YAHOO, platform="Yahoo News", status=CommentStatus.NONE_PRESENT):
    return Article(requested_url=url, canonical_url="https://publisher.example.org/syndicated",
                   platform=platform, source_adapter=f"{platform}Adapter", retrieved_at=NOW,
                   article_text="The same syndicated body.", comments_status=status,
                   comments=[Comment(comment_id="same", article_url=url, comment_text="Independent reply",
                                     retrieved_at=NOW)])


def result(row):
    return ExtractionResult(requested_url=row.requested_url, success=True, article=row, retrieved_at=NOW)


def test_history_requires_local_export_and_retains_previous_files(tmp_path):
    old = tmp_path / "articles.json"
    old.write_text("invalid legacy sample", encoding="utf-8")
    history = CollectionHistory(tmp_path)
    row = article(status=CommentStatus.NOT_LOADED)
    first = export_collection([row], tmp_path)
    history.record_collection([result(row)], first)
    assert history.index().matches(ArticleIdentity.from_url(YAHOO))
    assert not history.index(retry_incomplete=True).matches(ArticleIdentity.from_url(YAHOO))
    assert old.read_text(encoding="utf-8") == "invalid legacy sample"
    second = export_collection([row], tmp_path)
    assert second["json"] != first["json"] and Path(first["json"]).is_file()
    Path(first["json"]).unlink()
    Path(second["json"]).unlink()
    assert not history.index().matches(ArticleIdentity.from_url(YAHOO))
    assert any("missing" in note for note in history.warnings)


def test_failed_export_and_corrupt_index_do_not_claim_success(tmp_path):
    history = CollectionHistory(tmp_path)
    row = article()
    with patch("src.collectors.history.CSVExporter.export", side_effect=OSError("controlled failure")):
        with pytest.raises(OSError):
            export_collection([row], tmp_path)
    assert not history.index().matches(ArticleIdentity.from_url(YAHOO))
    assert not history.path.exists()
    history.path.write_text("bad JSON", encoding="utf-8")
    assert not history.index().matches(ArticleIdentity.from_url(YAHOO))
    assert "Original history preserved" in history.warnings[-1]
    with pytest.raises(ValueError, match="unreadable"):
        history.record_collection([], {})
    assert history.path.read_text(encoding="utf-8") == "bad JSON"


def test_syndicated_articles_and_comments_have_separate_csv_joins(tmp_path):
    paths = export_collection([article(), article(MSN, "MSN")], tmp_path)
    with open(paths["articles_csv"], encoding="utf-8-sig", newline="") as source:
        articles = list(csv.DictReader(source))
    with open(paths["comments_csv"], encoding="utf-8-sig", newline="") as source:
        comments = list(csv.DictReader(source))
    assert [row["article_id"] for row in articles] == [YAHOO, MSN]
    assert [row["article_id"] for row in comments] == [YAHOO, MSN]


def test_partial_upload_preserves_local_exports_and_blocks_comment_retry(tmp_path):
    row = article(status=CommentStatus.AVAILABLE)
    row.comments.append(Comment(comment_id="reply", article_url=YAHOO, parent_comment_id="same",
                                depth=1, comment_text="Preserve this reply", retrieved_at=NOW))
    paths = export_collection([row], tmp_path)
    original = {path: Path(path).read_bytes() for path in paths.values()}
    history = CollectionHistory(tmp_path)
    history.record_collection([result(row)], paths)
    dataset = SupabaseMapper.build_staging_dataset([row])
    client = Mock(config=SupabaseClientConfig(url="https://fixture.invalid", publishable_key="sb_publishable_fixture"),
                  auth_token=None)
    client.is_authenticated.return_value = False
    client.get.return_value = (200, [])
    client.post.side_effect = [(201, [{"id": 101}]), (201, [{"id": 201}]), (400, {})]
    uploader = SupabaseUploader(client)
    summary = uploader.execute_upload(dataset, uploader.run_dry_run(dataset))
    assert not summary.success
    assert (summary.articles_inserted, summary.comments_inserted, summary.comments_failed) == (1, 1, 1)
    assert client.post.call_args.args[1]["parent_comment_id"] == 201
    history.record_upload(paths["json"], dataset, summary)
    [history_row] = json.loads(history.path.read_text(encoding="utf-8"))["records"]
    assert history_row["database"] == "confirmed_present" and history_row["database_id"] == 101
    assert {path: Path(path).read_bytes() for path in paths.values()} == original

    client.get.side_effect = [(200, [{"id": 101, "url": YAHOO, "title": None,
                                    "content_hash": dataset.articles[0].content_hash}]), (200, [])] * 2
    retry = uploader.execute_upload(dataset, uploader.run_dry_run(dataset))
    assert retry.articles_linked == 1 and retry.comments_skipped == 2
    assert client.post.call_count == 3
