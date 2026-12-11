"""Regression tests for independent discovery runs, mapping and isolated replay."""

import csv
import json
from pathlib import Path
from queue import Queue
from threading import Event
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock
from xml.sax.saxutils import escape

import pytest

from src.collectors.history import CollectionHistory, export_collection
from src.browser import BrowserFetchResult
from src.collectors.yahoo import YahooAdapter
from src.discovery.search import CandidateDiscoverer
from src.gui import app as gui
from src.integrations.supabase import SupabaseClientConfig, SupabaseCSVExporter, SupabaseMapper, SupabaseUploader
from src.models.article import Article
from src.extraction.comments import CommentExtractionResult
from src.models.comment_status import CommentStatus
from src.models.discovery_provenance import InputProvenance
from src.models.extraction import ExtractionResult


YAHOO = "https://tech.yahoo.com/ai/articles/kira-123.html"
MSN = "https://www.msn.com/en-us/news/education/test/ar-AA1WCoGY"
MANUAL = "https://www.yahoo.com/news/articles/manual-456.html"
NOW = "2026-12-05T00:00:00Z"


def discover(url, terms, mode, **targets):
    wrapper = "https://www.bing.com/news/apiclick.aspx?url=" + escape(url)

    def fetcher(_url, *, params, **kwargs):
        item = f"<item><title>AI in Education for Teachers</title><link>{wrapper}</link></item>"
        return SimpleNamespace(status_code=200, text=f"<rss><channel>{item if params['first'] == 1 else ''}</channel></rss>")

    [candidate] = CandidateDiscoverer().discover("Classrooms", include_keywords=terms, include_keyword_mode=mode,
                                                exclude_keywords=["  Games  ", "ADS"], max_candidates=1,
                                                http_fetcher=fetcher, **targets)
    return candidate


def article(url, platform, adapter, origin=None, **values):
    return Article(requested_url=url, platform=platform, source_adapter=adapter, retrieved_at=NOW,
                   original_publisher="Fixture Publisher", title="Fixture headline", article_text=f"Body published at {url}",
                   input_provenance=origin, keyword=origin.keyword if origin else None, **values)


def test_runs_record_order_case_mode_and_exclusions():
    entries = [discover(YAHOO, [" aI ", "Education"], "ALL", include_msn=False),
               discover(MSN, ["Teachers", "AI"], "ANY", include_yahoo=False, target_msn=1)]
    first, second = [entry.provenance.configuration for entry in entries]
    assert first.keyword == "aI AND Education" and second.keyword == "Teachers OR AI"
    assert first.include_keywords == ("aI", "Education") and first.exclude_keywords == ("Games", "ADS")
    assert first.run_id != second.run_id and first.query == "Classrooms"
    assert entries[0].provenance.original_candidate_url.endswith(YAHOO)
    with pytest.raises(ValueError):
        first.query = "changed"


def test_gui_import_tracks_exact_live_input_and_frozen_run(monkeypatch, tmp_path):
    root = gui.tk.Tk()
    try:
        root.withdraw()
        app = gui.CollectionApp(root)
        assert not app.url_text.get("1.0", "end-1c")
        one = discover(MSN, ["AI", "Education"], "ALL", include_yahoo=False)
        two = discover(YAHOO, ["AI", "Teachers"], "ANY", include_msn=False)
        dialog = gui.CandidateDiscoveryDialog(root, on_import_callback=app._on_candidates_imported)
        dialog.is_discovering = True
        dialog.queue.put(("DONE", [one], "Classrooms", None))
        dialog._poll_discovery_queue()
        dialog.ent_inc.delete(0, gui.tk.END)
        dialog.ent_inc.insert(0, "New, different terms")
        dialog.ent_query.delete(0, gui.tk.END)
        dialog.ent_query.insert(0, "Not the discovery query")
        dialog._on_import_clicked()
        app._on_candidates_imported([two], "Classrooms")
        alias = discover(MSN.replace("/education/test/", "/us/new-slug/"), ["AI", "Teachers"], "ANY", include_yahoo=False)
        app._on_candidates_imported([alias], "Classrooms")
        assert app.input_provenance[MSN].keyword == "AI AND Education"
        assert app.input_provenance[YAHOO].keyword == "AI OR Teachers"
        assert alias.url not in app.input_provenance
        assert app.ent_topic.get() == "Classrooms"

        app.url_text.delete("1.0", "2.0")
        root.update()
        app.url_text.insert("end-1c", MSN + "\n")
        root.update()
        assert MSN not in app.input_provenance
        app.ent_topic.insert(0, "A new label")
        assert app.input_provenance[YAHOO].keyword == "AI OR Teachers"

        source_file = tmp_path / "urls.txt"
        source_file.write_text(MANUAL, encoding="utf-8")
        monkeypatch.setattr(gui.filedialog, "askopenfilename", lambda **kwargs: str(source_file))
        app._on_load_file_clicked()
        assert set(app.input_provenance) == {MANUAL} and app.input_provenance[MANUAL].origin == "file"
        assert app.input_provenance[MANUAL].keyword is None
        monkeypatch.setattr(gui.simpledialog, "askstring", lambda *args, **kwargs: "Explicit keyword")
        app._on_assign_keyword()
        assert app.input_provenance[MANUAL].assigned_keyword == "Explicit keyword"
        assert app.input_provenance[MANUAL].discovery is None
        app._on_clear_urls_clicked()
        assert not app.input_provenance and not app.url_text.get("1.0", "end-1c")
    finally:
        root.destroy()


def test_new_staging_columns_and_dry_run_binding(tmp_path):
    candidate = discover(YAHOO, ["AI", "Teachers"], "ANY", include_msn=False)
    origin = InputProvenance(origin="discovery", discovery=candidate.provenance)
    rows = [article(YAHOO, "Yahoo News", "YahooAdapter", origin, updated_datetime=NOW),
            article(MSN, "MSN", "MSNAdapter", InputProvenance(origin="manual"), publication_datetime=NOW)]
    paths = export_collection(rows, tmp_path)
    with Path(paths["articles_csv"]).open(encoding="utf-8-sig", newline="") as source:
        local = list(csv.DictReader(source))
    assert (local[0]["keyword"], json.loads(local[0]["input_provenance"])["origin"]) == ("AI OR Teachers", "discovery")
    assert local[0]["original_publisher"] == "Fixture Publisher"
    staging = SupabaseMapper.build_staging_dataset(rows)
    assert not staging.validation_errors
    yahoo, msn = staging.articles
    assert (yahoo.source, yahoo.source_type, yahoo.keyword, yahoo.published_date) == ("Yahoo", "News", "AI OR Teachers", None)
    assert (msn.source, msn.keyword, msn.published_date) == ("MSN", None, "2026-12-05")

    client = Mock(config=SupabaseClientConfig(url="https://fixture.invalid", publishable_key="sb_publishable_fixture"), auth_token=None)
    client.is_authenticated.return_value = False
    client.get.return_value = (200, [])
    client.post.side_effect = [(201, [{"id": 3}]), (201, [{"id": 4}])]
    uploader = SupabaseUploader(client)
    dry = uploader.run_dry_run(staging)
    subset = uploader.upload_ready_subset(staging, dry)
    verification = SupabaseCSVExporter.export(subset, str(tmp_path))
    with Path(verification["articles_csv"]).open(encoding="utf-8-sig", newline="") as source:
        [first, second] = list(csv.DictReader(source))
    assert (first["keyword"], first["source_type"], first["published_date"]) == ("AI OR Teachers", "News", "")
    assert second["keyword"] == ""
    yahoo.keyword = "Changed"
    assert not uploader.execute_upload(staging, dry).success and not client.post.called
    yahoo.keyword = "AI OR Teachers"
    yahoo.source_type = "Opinion"
    assert not uploader.is_current(staging, dry)
    yahoo.source_type = "News"
    assert uploader.execute_upload(staging, dry).articles_inserted == 2
    payloads = [call.args[1] for call in client.post.call_args_list]
    assert payloads[0]["content_hash"] == yahoo.content_hash and payloads[0]["published_date"] is None
    assert payloads[1]["keyword"] is None and payloads[1]["source_type"] == "News"


def test_conflicting_adapter_is_blocked_and_legacy_fields_are_optional():
    row = article(YAHOO, "Yahoo News", "MSNAdapter", publication_datetime="2026-02-30", updated_datetime=NOW)
    stage = SupabaseMapper.build_staging_dataset([row])
    assert stage.validation_errors
    assert stage.articles[0].published_date is None
    legacy = Article.model_validate(row.model_dump(exclude={"keyword", "source_type", "input_provenance"}))
    assert legacy.keyword is None and legacy.source_type is None and legacy.input_provenance is None
