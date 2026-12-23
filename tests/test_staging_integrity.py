"""Staging integrity check for orphaned inbox events (T-103).

Tests written before implementation: all must fail until check_staging() exists.
"""

import os
import subprocess
import sys

import pytest
from unittest.mock import patch
from typer.testing import CliRunner


class TestCheckStagingNotExist:
    """check_staging does not exist yet — these fail by design."""

    def test_check_staging_method_exists(self):
        from upii.analysis.diagnostics import Doctor
        doc = Doctor()
        assert hasattr(doc, "check_staging")

    def test_check_all_includes_staging(self):
        from upii.analysis.diagnostics import Doctor
        doc = Doctor()
        result = doc.check_all()
        assert "staging" in result


# --- helpers for staging fixture tests ---

@pytest.fixture
def staging_db(tmp_path, monkeypatch):
    """Return a (db_path, StagingDB) tuple. DB is init'd by caller."""
    db_path = str(tmp_path / "staging.db")
    monkeypatch.setattr(
        "upii.core.config.config.staging_db_path", db_path
    )
    from upii.ambient.storage import StagingDB
    sdb = StagingDB()
    sdb.init_db()
    return db_path, sdb


@pytest.fixture
def staging_no_init(tmp_path, monkeypatch):
    """Staging path but init is never called."""
    db_path = str(tmp_path / "no_staging.db")
    monkeypatch.setattr(
        "upii.core.config.config.staging_db_path", db_path
    )
    yield db_path


# --- staging DB checks ---

class TestCheckStagingPassing:
    """Tests that should PASS once check_staging is implemented correctly."""

    def test_no_staging_db_returns_ready(self, staging_no_init):
        from upii.analysis.diagnostics import Doctor
        doc = Doctor()
        result = doc.check_staging()
        assert result.startswith("READY"), result

    def test_empty_events_table_ok(self, staging_db):
        db_path, sdb = staging_db
        from upii.analysis.diagnostics import Doctor
        doc = Doctor()
        result = doc.check_staging()
        assert result.startswith("OK"), result

    def test_pending_non_delete_event_with_staging_docs_ok(self, staging_db):
        """A pending event that HAS a staging_docs row should not be flagged."""
        _, sdb = staging_db
        event_id = sdb.add_event("created", "/tmp/test_file.md")
        # Simulate add_staging_doc by inserting directly (we need the event_id)
        import sqlite3
        conn = sqlite3.connect(sdb.db_path)
        conn.execute(
            "INSERT INTO staging_docs (staging_id, source_event_id, file_path, content_hash) VALUES (?, ?, ?, ?)",
            ("sid1", event_id, "/tmp/test_file.md", "abc"),
        )
        conn.commit()
        conn.close()

        from upii.analysis.diagnostics import Doctor
        doc = Doctor()
        result = doc.check_staging()
        assert result.startswith("OK"), result

    def test_pending_non_delete_event_no_staging_docs_warns(self, staging_db):
        """A pending non-delete event without a staging_docs row should be WARN."""
        _, sdb = staging_db
        event_id = sdb.add_event("created", "/tmp/orphan_file.md")
        # Do NOT add a staging_docs row for this event

        from upii.analysis.diagnostics import Doctor
        doc = Doctor()
        result = doc.check_staging()
        assert result.startswith("WARN"), f"Expected WARN, got: {result}"
        assert event_id[:8] in result

    def test_pending_delete_event_no_staging_docs_ok(self, staging_db):
        """A pending DELETE event without staging_docs is NOT flagged (by design)."""
        _, sdb = staging_db
        event_id = sdb.add_event("deleted", "/tmp/deleted_file.md")

        from upii.analysis.diagnostics import Doctor
        doc = Doctor()
        result = doc.check_staging()
        assert "WARN" not in result, f"Delete events should not be flagged: {result}"

    def test_mixed_one_orphaned_warns(self, staging_db):
        """One orphaned + one healthy -> WARN with orphaned event_id."""
        _, sdb = staging_db
        # Create two events: one with staging_docs, one without
        event_with = sdb.add_event("created", "/tmp/has_staging.md")
        event_without = sdb.add_event("created", "/tmp/orphan.md")

        import sqlite3
        conn = sqlite3.connect(sdb.db_path)
        conn.execute(
            "INSERT INTO staging_docs (staging_id, source_event_id, file_path, content_hash) VALUES (?, ?, ?, ?)",
            ("sid1", event_with, "/tmp/has_staging.md", "abc"),
        )
        conn.commit()
        conn.close()

        from upii.analysis.diagnostics import Doctor
        doc = Doctor()
        result = doc.check_staging()
        assert result.startswith("WARN"), result
        # The orphaned event_id should appear, but not the healthy one
        assert event_without[:8] in result
        assert event_with[:8] not in result


class TestRemediationHint:
    """The remediation function returns a hint for staging."""

    def test_remediation_for_staging(self):
        from upii.analysis.diagnostics import remediation
        hint = remediation("staging", "WARN: orphaned event")
        assert hint != "", f"Expected non-empty hint, got: {hint}"


# --- CLI output ---

class TestCliDoctorStagingCheck:
    """Verify the doctor CLI surfaces the staging check."""

    @patch("upii.analysis.diagnostics.Doctor.check_model", return_value="OK (mocked)")
    def test_doctor_cli_includes_staging(self, _mock, tmp_path, monkeypatch):
        db_path = str(tmp_path / "no_staging.db")
        monkeypatch.setattr(
            "upii.core.config.config.staging_db_path", db_path
        )
        from upii.cli import app

        result = CliRunner().invoke(app, ["doctor"])
        assert "staging" in result.output, f"'staging' not in doctor output:\n{result.output}"


# --- T-043: zero ML imports invariant ---

def test_check_staging_imports_no_transformer():
    """Importing diagnostics and running check_staging must not load sentence_transformers/huggingface_hub/torch."""
    code = (
        "import sys\n"
        "import upii.analysis.model_cache\n"
        "import upii.analysis.diagnostics\n"
        "import upii.cli\n"
        "_bad = [m for m in sorted(sys.modules.keys()) if\n"
        "  m == 'sentence_transformers' or m.startswith('sentence_transformers.') or\n"
        "  m == 'huggingface_hub' or m.startswith('huggingface_hub.') or\n"
        "  m == 'torch' or m.startswith('torch.')]\n"
        "print(','.join(_bad))\n"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True,
        env={k: v for k, v in os.environ.items()}, timeout=30,
    )
    assert out.returncode == 0, out.stderr
    loaded = [m for m in out.stdout.strip().split(",") if m] if out.stdout.strip() else []
    assert len(loaded) == 0, f"Heavy modules loaded: {loaded}"


# --- read-only invariant ---

class TestCheckStagingReadOnly:
    """check_staging must not modify the staging DB."""

    def test_no_rows_inserted_or_updated(self, staging_db):
        _, sdb = staging_db
        import sqlite3
        conn = sqlite3.connect(sdb.db_path)
        event_id_before = conn.execute("SELECT count(*) FROM events").fetchone()[0]
        docs_before = conn.execute("SELECT count(*) FROM staging_docs").fetchone()[0]
        conn.close()

        from upii.analysis.diagnostics import Doctor
        doc = Doctor()
        doc.check_staging()

        conn = sqlite3.connect(sdb.db_path)
        event_after = conn.execute("SELECT count(*) FROM events").fetchone()[0]
        docs_after = conn.execute("SELECT count(*) FROM staging_docs").fetchone()[0]
        conn.close()

        assert event_id_before == event_after, "check_staging inserted into events"
        assert docs_before == docs_after, "check_staging modified staging_docs"
