"""Local-only usage metrics (MetricsCollector) and the anonymised export.

Every test points config.db_path at a temp folder and starts from a fresh
MetricsCollector singleton; monkeypatch restores both afterwards.
"""
import datetime
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from upii.analysis import metrics as metrics_mod
from upii.analysis.metrics import MetricsCollector
from upii.core.config import config
from upii.storage.db import DB

SRC = str(Path(__file__).resolve().parents[1] / "src")
EMPTY_EXPORT = {"daily": [], "latency": {}, "errors": {}}
DAILY_KEYS = {"date", "queries", "explicit_ingest", "passive_ingest", "total_docs", "db_size_mb"}

# Labels that must never be stored or exported.
REJECTED_LABELS = [
    "/home/alice/notes/secret.md",          # POSIX path
    "C:\\Users\\alice\\notes.md",           # Windows path
    "alice.sharma@example.com",             # email
    "https://example.com/private?q=1",      # URL
    "a" * 64,                               # 64-hex chunk id length
    "0123456789abcdef" * 4,                 # a real-looking chunk id
    "x" * 33,                               # over the 32-character cap
    "Search",                               # uppercase
    "ask local",                            # space
    "",                                     # empty
    "-search",                              # must start with a letter or digit
    "call +91 98765 43210",                 # phone in text
]
ACCEPTED_LABELS = ["search", "ask.local", "ingest-pdf", "model_timeout", "e2", "x" * 32]


@pytest.fixture
def db(tmp_path, monkeypatch):
    """Fresh upii.db in a temp folder and a fresh collector singleton."""
    monkeypatch.setattr(config, "db_path", str(tmp_path / "upii.db"))
    monkeypatch.setattr(MetricsCollector, "_instance", None)
    database = DB()
    database.init_db()
    return database


def _rows(table):
    """Row count of a metrics table; 0 when the database or table does not exist."""
    if not os.path.exists(config.db_path):
        return 0
    conn = sqlite3.connect(config.db_path)
    try:
        return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    except sqlite3.OperationalError:
        return 0
    finally:
        conn.close()


# -- daily counters -------------------------------------------------------------
def test_counters_tracked(db):
    collector = MetricsCollector()
    collector.track_query()
    collector.track_query()
    collector.track_explicit_ingest(5)
    collector.track_passive_ingest(2)

    rows = collector.get_history()
    assert len(rows) == 1
    assert rows[0]["queries_count"] == 2
    assert rows[0]["explicit_ingest_count"] == 5
    assert rows[0]["passive_ingest_count"] == 2


def test_snapshot_counts_documents(db):
    conn = db.get_connection()
    conn.execute("INSERT INTO documents (doc_id, source_path, source_type, content_hash) "
                 "VALUES ('d1', 'a.md', 'md', 'h1')")
    conn.commit()
    conn.close()

    collector = MetricsCollector()
    collector.update_db_snapshot()
    row = collector.get_history()[0]
    assert row["total_docs_count"] == 1
    assert row["db_size_mb"] > 0


def test_get_history_limits(db):
    conn = db.get_connection()
    for day in ("2026-12-01", "2026-12-02", "2026-12-03"):
        conn.execute("INSERT INTO daily_metrics (date, queries_count) VALUES (?, 1)", (day,))
    conn.commit()
    conn.close()

    collector = MetricsCollector()
    assert [r["date"] for r in collector.get_history(limit=2)] == ["2026-12-03", "2026-12-02"]
    assert len(collector.get_history(limit=None)) == 3
    assert collector.get_history(limit=0) == []


# -- latency --------------------------------------------------------------------
def test_latency_percentiles_exact(db):
    collector = MetricsCollector()
    for ms in (100, 10, 40):
        collector.track_latency("search", ms)
    collector.track_latency("ask", 7.26)

    latency = collector.export_anonymized()["latency"]
    # Linear interpolation over sorted [10, 40, 100]: p50 = 40, p95 = 40 + 0.9 * 60 = 94.
    assert latency == {"search": {"p50": 40.0, "p95": 94.0, "count": 3},
                       "ask": {"p50": 7.3, "p95": 7.3, "count": 1}}


def test_latency_persists_across_instances(db, monkeypatch):
    MetricsCollector().track_latency("search", 25)
    monkeypatch.setattr(MetricsCollector, "_instance", None)
    assert MetricsCollector().export_anonymized()["latency"] == {
        "search": {"p50": 25.0, "p95": 25.0, "count": 1}}


@pytest.mark.parametrize("ms", [float("nan"), float("inf"), float("-inf"), -1, -0.5, "10", None, True])
def test_latency_rejects_invalid_values(db, ms):
    collector = MetricsCollector()
    collector.track_latency("search", ms)
    assert _rows("metrics_latency") == 0
    assert collector.export_anonymized()["latency"] == {}


def test_latency_accepts_zero(db):
    collector = MetricsCollector()
    collector.track_latency("search", 0)
    assert collector.export_anonymized()["latency"] == {"search": {"p50": 0.0, "p95": 0.0, "count": 1}}


# -- percentile -------------------------------------------------------------------
@pytest.mark.parametrize("p", [-1, -0.001, 100.001, 101, float("nan")])
def test_percentile_out_of_range_raises(db, p):
    with pytest.raises(ValueError):
        MetricsCollector()._percentile([1.0, 2.0], p)


def test_percentile_bounds_and_empty(db):
    collector = MetricsCollector()
    samples = [5.0, 1.0, 3.0]
    assert collector._percentile(samples, 0) == 1.0
    assert collector._percentile(samples, 100) == 5.0
    assert collector._percentile(samples, 50) == 3.0
    assert collector._percentile([], 50) == 0.0


# -- errors -----------------------------------------------------------------------
def test_errors_counted_and_persisted(db, monkeypatch):
    collector = MetricsCollector()
    collector.track_error("timeout")
    collector.track_error("timeout")
    collector.track_error("model_unavailable")
    monkeypatch.setattr(MetricsCollector, "_instance", None)
    assert MetricsCollector().export_anonymized()["errors"] == {"timeout": 2, "model_unavailable": 1}


# -- label allowlist ----------------------------------------------------------------
@pytest.mark.parametrize("label", REJECTED_LABELS)
def test_latency_label_rejected(db, label):
    collector = MetricsCollector()
    collector.track_latency(label, 10)
    assert _rows("metrics_latency") == 0
    assert collector.export_anonymized()["latency"] == {}


@pytest.mark.parametrize("label", REJECTED_LABELS)
def test_error_label_rejected(db, label):
    collector = MetricsCollector()
    collector.track_error(label)
    assert _rows("metrics_errors") == 0
    assert collector.export_anonymized()["errors"] == {}


@pytest.mark.parametrize("label", ACCEPTED_LABELS)
def test_short_token_labels_accepted(db, label):
    collector = MetricsCollector()
    collector.track_latency(label, 10)
    collector.track_error(label)
    export = collector.export_anonymized()
    assert export["latency"] == {label: {"p50": 10.0, "p95": 10.0, "count": 1}}
    assert export["errors"] == {label: 1}


def test_non_string_label_rejected(db):
    collector = MetricsCollector()
    collector.track_latency(None, 10)
    collector.track_error(123)
    assert _rows("metrics_latency") == 0 and _rows("metrics_errors") == 0


def test_rejected_label_text_is_not_logged(db, monkeypatch):
    fake = MagicMock()
    monkeypatch.setattr(metrics_mod, "logger", fake)
    collector = MetricsCollector()
    collector.track_latency("/home/alice/notes/secret.md", 10)
    collector.track_error("alice.sharma@example.com")

    calls = fake.method_calls
    assert len(calls) == 2  # one warning per rejected label
    logged = " ".join(str(c) for c in calls)
    assert "alice" not in logged and "secret" not in logged and "@" not in logged


# -- anonymised export ------------------------------------------------------------
def test_export_daily_rows_exact(db):
    collector = MetricsCollector()
    collector.track_query()
    collector.track_query()
    collector.track_explicit_ingest(3)
    collector.track_passive_ingest(1)
    collector.update_db_snapshot()

    daily = collector.export_anonymized()["daily"]
    assert len(daily) == 1
    row = daily[0]
    assert set(row) == DAILY_KEYS
    assert row["date"] == datetime.date.today().isoformat()
    assert (row["queries"], row["explicit_ingest"], row["passive_ingest"], row["total_docs"]) == (2, 3, 1, 0)
    assert isinstance(row["db_size_mb"], float)


def test_export_has_no_pii(db):
    """Seed real synthetic PII everywhere the collector can see, then search the export for it."""
    pii = ["/home/alice.sharma/notes", "alice.sharma@example.com", "Alice Sharma",
           "+91 98765 43210", "4111 1111 1111 1111", "https://example.com/private",
           "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"]
    conn = db.get_connection()
    conn.execute(
        "INSERT INTO documents (doc_id, source_path, source_type, content_hash) VALUES (?, ?, ?, ?)",
        ("doc-1", "/home/alice.sharma/notes/alice.sharma@example.com.md", "md", pii[-1]))
    conn.commit()
    conn.close()

    collector = MetricsCollector()
    collector.log_mcp_call("upii_search", "Call Alice Sharma on +91 98765 43210 about card "
                           "4111 1111 1111 1111, see https://example.com/private", [pii[-1]])
    collector.track_query()
    collector.track_latency("search", 12)
    collector.track_error("timeout")
    for label in pii:  # every PII string offered as a label is dropped
        collector.track_latency(label, 5)
        collector.track_error(label)
    collector.update_db_snapshot()

    export = collector.export_anonymized()
    assert set(export) == {"daily", "latency", "errors"}
    assert all(set(row) == DAILY_KEYS for row in export["daily"])
    assert set(export["latency"]) == {"search"} and set(export["errors"]) == {"timeout"}
    text = json.dumps(export)
    for value in pii + ["alice", "sharma", "example.com", "/home", "upii_search", ".md"]:
        assert value.lower() not in text.lower(), value


def test_export_without_database_is_empty_and_creates_nothing(tmp_path, monkeypatch):
    db_path = tmp_path / "upii.db"
    monkeypatch.setattr(config, "db_path", str(db_path))
    monkeypatch.setattr(MetricsCollector, "_instance", None)
    collector = MetricsCollector()
    assert collector.export_anonymized() == EMPTY_EXPORT
    assert collector.get_history() == [] and collector.get_mcp_calls() == []
    assert not db_path.exists()


# -- real `upii metrics export` runs ----------------------------------------------
def _cli_export(folder):
    env = dict(os.environ, PYTHONPATH=SRC + os.pathsep + os.environ.get("PYTHONPATH", ""))
    for var in ("UPII_LLM_PROVIDER", "GEMINI_API_KEY"):
        env.pop(var, None)
    return subprocess.run(
        [sys.executable, "-c", "from upii.cli import app; app()", "metrics", "export", "--out", "out.json"],
        cwd=folder, env=env, capture_output=True, text=True, timeout=300)


def test_cli_metrics_export_seeded(db, tmp_path):
    collector = MetricsCollector()
    collector.track_query()
    collector.track_explicit_ingest(2)
    collector.track_latency("search", 12)
    collector.track_error("timeout")

    result = _cli_export(tmp_path)
    assert result.returncode == 0, result.stderr[-2000:]
    data = json.loads((tmp_path / "out.json").read_text(encoding="utf-8"))
    assert set(data) == {"daily", "latency", "errors"}
    assert len(data["daily"]) == 1
    row = data["daily"][0]
    assert set(row) == DAILY_KEYS
    assert (row["queries"], row["explicit_ingest"], row["passive_ingest"]) == (1, 2, 0)
    assert data["latency"] == {"search": {"p50": 12.0, "p95": 12.0, "count": 1}}
    assert data["errors"] == {"timeout": 1}


def test_cli_metrics_export_in_empty_folder(tmp_path):
    folder = tmp_path / "empty"
    folder.mkdir()
    result = _cli_export(folder)
    assert result.returncode == 0, result.stderr[-2000:]
    assert json.loads((folder / "out.json").read_text(encoding="utf-8")) == EMPTY_EXPORT
    # No memory store is created. (The CLI's own upii.log may appear, as for any command.)
    assert not (folder / "upii.db").exists()
    assert not any(p.suffix == ".db" for p in folder.iterdir())
