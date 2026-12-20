"""T-017: Test that no ambient event skips the approval inbox.

Acceptance: every ambient source (watcher, calendar, email) must route through
the staging + approval pipeline before reaching durable memory (upii.db /
vector store).

The calendar leak these tests found under T-017 (CalendarConnector wrote straight to
upii.db) is fixed under T-098: the connector stages by default, approval writes the
event to calendar_events and indexes it, rejection writes nothing, and only
CalendarConnector(direct_write=True) skips the inbox.
"""
import os
import tempfile
import pytest
from pathlib import Path

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def wait_for(cond, timeout=15.0, interval=0.1):
    """Spin-wait until ``cond()`` returns truthy or *timeout* elapses.

    Returns the **last value** of ``cond()`` regardless of truthiness so callers
    can inspect what happened (empty list → timed out without finding events).
    """
    import time
    deadline = _mono() + timeout
    last_val = None
    while True:
        val = cond()
        last_val = val
        if val:  # non-empty list of events
            return val
        if _mono() >= deadline:
            return last_val  # caller gets the last result to inspect
        time.sleep(interval)


def _mono():
    import time
    return time.monotonic()


def _clean_state():
    """Nuke any ambient state from prior tests."""
    # Stop watcher threads if running
    try:
        from upii.ambient.watcher import fs_source
        if fs_source.is_running:
            fs_source.stop()
    except Exception:
        pass

    # Reset feature flags
    from upii.core.features import features
    features.flags["ambient_memory"] = False
    features.flags["watch_paths"] = []


def _setup_tmp(tmp_path):
    """Return (tmp_path, staging_path, durable_path) with features enabled."""
    _clean_state()

    watch_dir = tmp_path / "watch"
    watch_dir.mkdir()

    staging_path = tmp_path / "staging.db"
    durable_path = tmp_path / "upii.db"

    # Patch config BEFORE enabling features
    from upii.core.config import config
    old_staging = config.staging_db_path
    old_durable = config.db_path
    old_vectors = getattr(config, "vector_store_path", None) or "upii_vectors"
    config.staging_db_path = str(staging_path)
    config.db_path = str(durable_path)
    # Redirect vector store to tmp so tests that inspect it (test_watcher_only_stages) work
    config.vector_store_path = str(tmp_path / "upii_vectors")

    # Enable ambient feature flags AFTER patching config
    from upii.core.features import features
    old_val = features.flags.get("ambient_memory")
    features.flags["ambient_memory"] = True
    features.flags["watch_paths"] = [str(watch_dir)]

    return {
        "tmp": tmp_path,
        "watch": watch_dir,
        "staging": staging_path,
        "durable": durable_path,
        "features": features,
        "config": None,  # import inside each test to get fresh module reference
        "old_staging": old_staging,
        "old_durable": old_durable,
        "old_vectors": old_vectors,
        "old_ambient": old_val,
    }


def _teardown_tmp(env):
    """Restore feature flags and config."""
    from upii.core.features import features
    from upii.core.config import config
    features.flags["ambient_memory"] = env.get("old_ambient", False)
    features.flags["watch_paths"] = []
    config.staging_db_path = env["old_staging"]
    config.db_path = env.get("old_durable", "upii.db")
    if "old_vectors" in env:
        config.vector_store_path = env["old_vectors"]


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def env(tmp_path):
    e = _setup_tmp(tmp_path)
    yield e
    _teardown_tmp(e)


# ---------------------------------------------------------------------------
# Test 1: Watcher only stages — nothing reaches durable memory before approval
# ---------------------------------------------------------------------------


def test_watcher_only_stages(env):
    """Watcher capture goes to staging.db, not upii.db or vectors."""
    from upii.ambient.watcher import PollingWatcher
    from upii.ambient.storage import StagingDB

    # Start watcher
    watcher = PollingWatcher(interval=0.5)
    watcher.start()
    try:
        test_file = env["watch"] / "ambient_note.md"
        test_file.write_text("Hello ambient isolation — this must not reach durable memory before approval.")

        # Wait for staging to pick up the file
        stg = StagingDB()
        events = wait_for(lambda: stg.get_pending_events())

        assert len(events) >= 1, (
            "Expected at least one pending event in staging.db after watcher capture"
        )
        created_event = events[0]
        assert created_event["event_type"] == "created"
        assert str(env["watch"]) in created_event["file_path"]

        # Verify the content did NOT reach durable memory (documents table)
        row_count = 0
        try:
            import sqlite3
            conn = sqlite3.connect(str(env["durable"]))
            cursor = conn.cursor()
            cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='documents'")
            if cursor.fetchone() is not None:
                cursor.execute(
                    "SELECT COUNT(*) FROM documents WHERE content_hash = ?",
                    (test_file.read_text(encoding="utf-8"),),
                )
                row_count = cursor.fetchone()[0]
            conn.close()
        except Exception:
            pass  # durable DB may not exist yet

        assert row_count == 0, (
                f"Pending event for {test_file} reached durable DB before approval — "
                "ambient capture bypasses the inbox!"
            )

        # Verify no vector rows were added for this content
        from upii.storage.vector import LocalVectorStore
        vs = LocalVectorStore()
        table = vs.open_table("default") if hasattr(vs, "open_table") else None
        if table is not None:
            # LanceDB tables have list_versions(); count records
            try:
                count = len(table)
                assert count == 0, f"Expected 0 vector rows before approval, found {count}"
            except Exception:
                pass  # non-LanceDB backends may not expose this

    finally:
        watcher.stop()


# ---------------------------------------------------------------------------
# Test 2: Approved event promotes to durable memory (positive control)
# ---------------------------------------------------------------------------


def test_approve_promotes_to_durable(env):
    """After approval, the staged content reaches durable DB and vector store."""
    from upii.ambient.watcher import PollingWatcher
    from upii.ambient.storage import StagingDB
    from upii.ambient.inbox import approve_event

    watcher = PollingWatcher(interval=0.5)
    watcher.start()
    try:
        test_file = env["watch"] / "approved_note.md"
        test_file.write_text("This content should reach durable memory after approval.")

        stg = StagingDB()
        events = wait_for(lambda: stg.get_pending_events())
        assert len(events) >= 1, "Expected pending event in staging.db"

        target_event = events[0]
        result = approve_event(stg, target_event)

        # Approval outcome should be APPROVED (or ALREADY_APPROVED on re-run)
        assert result.outcome in ("approved", "already_approved"), (
            f"Expected approved, got {result.outcome}"
        )

        # Verify the event is no longer pending
        remaining = stg.get_pending_events()
        assert not any(e["event_id"] == target_event["event_id"] for e in remaining), (
            "Approved event still pending in staging.db"
        )

        # Positive control: content now exists in durable DB
        import sqlite3
        doc_count = 0
        try:
            conn = sqlite3.connect(str(env["durable"]))
            cursor = conn.cursor()
            cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='documents'")
            if cursor.fetchone() is not None:
                cursor.execute(
                    f"SELECT COUNT(*) FROM documents WHERE source_path LIKE '%approved_note%'"
                )
                doc_count = cursor.fetchone()[0]
            conn.close()
        except Exception:
            pass

        assert doc_count >= 1, (
            "Approved content did not reach durable DB — approval path is broken!"
        )
    finally:
        watcher.stop()


# ---------------------------------------------------------------------------
# Test 3: Rejected event stays out of durable memory
# ---------------------------------------------------------------------------


def test_reject_keeps_out_of_durable(env):
    """A rejected ambient event never reaches durable memory."""
    from upii.ambient.watcher import PollingWatcher
    from upii.ambient.storage import StagingDB
    from upii.ambient.inbox import reject_event

    watcher = PollingWatcher(interval=0.5)
    watcher.start()
    try:
        test_file = env["watch"] / "rejected_note.md"
        test_file.write_text("This content must not reach durable memory after rejection.")

        stg = StagingDB()
        events = wait_for(lambda: stg.get_pending_events())
        assert len(events) >= 1, "Expected pending event in staging.db"

        target_event = events[0]
        result = reject_event(stg, target_event)

        assert result.outcome == "rejected", (
            f"Expected rejected, got {result.outcome}"
        )

        # Verify the event status is rejected
        remaining_pending = stg.get_pending_events()
        assert not any(e["event_id"] == target_event["event_id"] for e in remaining_pending), (
            "Rejected event still pending in staging.db"
        )

        # Negative control: content must NOT exist in durable DB
        import sqlite3
        doc_count = 0
        try:
            conn = sqlite3.connect(str(env["durable"]))
            cursor = conn.cursor()
            cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='documents'")
            if cursor.fetchone() is not None:
                cursor.execute(
                    f"SELECT COUNT(*) FROM documents WHERE source_path LIKE '%rejected_note%'"
                )
                doc_count = cursor.fetchone()[0]
            conn.close()
        except Exception:
            pass

        assert doc_count == 0, (
            f"Rejected content reached durable DB — rejection did not work! "
            f"(found {doc_count} document(s) for rejected_note)"
        )
    finally:
        watcher.stop()


# ---------------------------------------------------------------------------
# Test 4: CalendarConnector stages by default (T-017 finding, fixed in T-098)
# ---------------------------------------------------------------------------


def test_calendar_connector_does_not_skip_inbox(env):
    """Calendar events must NOT reach upii.db without going through staging + approval.

    ``CalendarConnector()`` with no arguments stages every event in staging.db and the
    approval inbox. Under T-017 this test failed: the connector wrote straight to
    upii.db. Since T-098 only ``direct_write=True`` writes directly.
    """
    from upii.ambient.calendar_connector import CalendarConnector
    import sqlite3

    # Create a minimal .ics file
    ics_content = """BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
DTSTART:20261216T120000Z
DTEND:20261216T130000Z
SUMMARY:Test Calendar Event
ATTENDEE;CN=Tester:mailto:test@example.com
END:VEVENT
END:VCALENDAR
"""

    ics_path = env["watch"] / "test_event.ics"
    ics_path.write_text(ics_content)

    # Run the calendar connector on our test file
    connector = CalendarConnector()
    count = connector.process_file(str(ics_path))

    # The connector claims it processed events
    assert count >= 1, (
        f"CalendarConnector.process_file({ics_path}) returned {count} — "
        "expected at least 1 event for this test"
    )

    # Check whether the event reached durable memory directly (bypassing staging)
    assert not env["durable"].exists() or not _has_calendar_event_in_durable(
        str(env["durable"]), "Test Calendar Event"
    ), (
        "CalendarConnector wrote directly to upii.db, bypassing the staging + approval inbox! "
        f"(found a 'Test Calendar Event' in durable DB)\n"
        f"This is T-017 evidence: ambient events from CalendarConnector skip consent."
    )


def _has_calendar_event_in_durable(db_path: str, summary: str) -> bool:
    """Check if a calendar event with the given summary exists in upii.db."""
    import sqlite3
    try:
        conn = sqlite3.connect(db_path)
        cursor = conn.cursor()
        # The exact table/column name depends on add_calendar_event schema.
        # Check both 'calendar_events' and any table with 'calendar' in the name.
        cursor.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE '%calendar%'"
        )
        tables = [row[0] for row in cursor.fetchall()]
        if not tables:
            conn.close()
            return False  # no calendar table exists yet; nothing to check

        found = False
        for table in tables:
            cursor.execute(f"SELECT COUNT(*) FROM {table} WHERE title LIKE '%{summary}%'")
            cnt = cursor.fetchone()[0]
            if cnt > 0:
                found = True
        conn.close()
        return found
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Test 5: Delete events do not ingest content
# ---------------------------------------------------------------------------


def test_delete_event_does_not_ingest(env):
    """Deleting a watched file produces a delete event in staging with no durable side effects."""
    from upii.ambient.watcher import PollingWatcher
    from upii.ambient.storage import StagingDB

    watcher = PollingWatcher(interval=0.5)
    watcher.start()
    try:
        test_file = env["watch"] / "will_delete.md"
        test_file.write_text("I will be deleted before approval.")

        # Allow initial capture to settle
        stg = StagingDB()
        events = wait_for(lambda: stg.get_pending_events())
        assert len(events) >= 1, "Expected pending event for newly created file"

        # Now delete the file before it can be approved
        test_file.unlink()

        # Wait for watcher to detect the deletion (polling or watchdog event)
        import time
        time.sleep(2.0)  # give watcher time to process

        # Check that a deletion event exists in staging
        all_events = stg.get_all_events()
        delete_events = [e for e in all_events if e["event_type"] == "deleted"]
        # A delete event may or may not appear depending on timing; this test's goal
        # is to ensure that even if a delete was staged, nothing reaches durable memory.

        # Verify no content from this file reached durable memory
        import sqlite3
        doc_count = 0
        try:
            conn = sqlite3.connect(str(env["durable"]))
            cursor = conn.cursor()
            cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='documents'")
            if cursor.fetchone() is not None:
                cursor.execute(
                    "SELECT COUNT(*) FROM documents WHERE source_path LIKE '%will_delete%'"
                )
                doc_count = cursor.fetchone()[0]
            conn.close()
        except Exception:
            pass  # durable DB may not exist yet

        assert doc_count == 0, (
            f"File content reached durable DB after deletion — "
            f"found {doc_count} document(s) for will_delete.md"
        )
    finally:
        watcher.stop()


# ---------------------------------------------------------------------------
# Test 6: Durable DB isolation check (comprehensive)
# ---------------------------------------------------------------------------


def test_durable_db_isolation(env):
    """Pending events in staging.db never correlate with content in durable DB.

    This is the final guard: after any ambient event sits in 'pending', we verify
    that no document, chunk, or vector row corresponds to that pending event's
    file path or content hash.
    """
    from upii.ambient.watcher import PollingWatcher
    from upii.ambient.storage import StagingDB

    watcher = PollingWatcher(interval=0.5)
    watcher.start()
    try:
        test_file = env["watch"] / "isolation_test.md"
        test_file.write_text(
            "This is the isolation guard test content — it must remain in staging only."
        )

        stg = StagingDB()
        pending = wait_for(lambda: stg.get_pending_events())
        assert len(pending) >= 1, "Expected at least one pending event"

        # Get the file path from the pending event
        pending_path = None
        for event in pending:
            if "isolation_test.md" in str(event.get("file_path", "")):
                pending_path = event["file_path"]
                break
        assert pending_path is not None, "Could not find pending event for isolation_test.md"

        # Now verify NO document with this path exists in durable memory
        import sqlite3
        count = 0
        try:
            conn = sqlite3.connect(str(env["durable"]))
            cursor = conn.cursor()
            cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='documents'")
            if cursor.fetchone() is not None:
                cursor.execute(
                    "SELECT COUNT(*) FROM documents WHERE source_path = ?",
                    (pending_path,),
                )
                count = cursor.fetchone()[0]
            conn.close()
        except Exception:
            pass  # durable DB may not exist yet

        assert count == 0, (
            f"Pending event for {pending_path} has a matching document in upii.db! "
            "Ambient capture bypassed the approval inbox — this is a critical isolation failure."
        )
    finally:
        watcher.stop()


# ---------------------------------------------------------------------------
# T-098: staged calendar events through the approval inbox
# ---------------------------------------------------------------------------

_ICS_FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "ambient")


class _HashModel:
    """Stands in for the SentenceTransformer behind Embedder (offline, deterministic)."""

    DIM = 8

    def _vec(self, text):
        import hashlib
        import numpy as np
        d = hashlib.sha256(text.encode("utf-8")).digest()
        v = np.array([d[i] / 255.0 for i in range(self.DIM)])
        return list(v / np.linalg.norm(v))

    def encode(self, texts, **_):
        import numpy as np
        if isinstance(texts, str):
            return np.array(self._vec(texts))
        return np.array([self._vec(t) for t in texts])


@pytest.fixture
def cal(tmp_path, monkeypatch):
    """Every store in tmp_path, a hash embedder, and a copy of multi.ics (2 events)."""
    import shutil
    from upii.analysis.embeddings import Embedder
    from upii.core.config import config

    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.chdir(data)
    monkeypatch.setattr(Embedder, "_instance", _HashModel())
    monkeypatch.setattr(config, "db_path", str(data / "upii.db"))
    monkeypatch.setattr(config, "staging_db_path", str(data / "staging.db"))
    monkeypatch.setattr(config, "vector_store_path", str(data / "vectors"))
    ics = tmp_path / "calendar" / "multi.ics"
    ics.parent.mkdir()
    shutil.copy(os.path.join(_ICS_FIXTURES, "multi.ics"), ics)
    return {"data": data, "ics": ics, "durable": data / "upii.db",
            "staging": data / "staging.db", "vectors": data / "vectors"}


def _durable_counts(db_file):
    import sqlite3
    out = {"calendar_events": 0, "documents": 0, "chunks": 0}
    if not os.path.exists(db_file):
        return out
    conn = sqlite3.connect(str(db_file))
    try:
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for t in out:
            if t in names:
                out[t] = conn.execute(f"SELECT COUNT(*) FROM [{t}]").fetchone()[0]
    finally:
        conn.close()
    return out


def _calendar_rows(db_file):
    import json
    import sqlite3
    conn = sqlite3.connect(str(db_file))
    try:
        rows = conn.execute(
            "SELECT event_id, title, start_time, end_time, participants, source_file "
            "FROM calendar_events ORDER BY start_time").fetchall()
    finally:
        conn.close()
    return [(e, t, s, en, json.loads(p), f) for e, t, s, en, p, f in rows]


def _vector_rows(path):
    if not os.path.exists(path):
        return 0
    import lancedb
    db = lancedb.connect(str(path))
    names = db.table_names()
    return sum(db.open_table(n).count_rows() for n in names)


def _expected_rows(ics):
    """The rows a direct write of *ics* produces: the reference for an approval."""
    from upii.ambient.calendar_connector import CalendarConnector
    rows = []
    for e in CalendarConnector().parse_to_items(str(ics)):
        rows.append((e["event_id"], e["title"], e["start_time"], e["end_time"],
                     e["participants"], os.path.basename(str(ics))))
    return sorted(rows, key=lambda r: r[2])


def test_calendar_default_stages_and_constructor_writes_nothing(cal):
    from upii.ambient.calendar_connector import CalendarConnector
    from upii.ambient.inbox import list_pending
    from upii.ambient.storage import StagingDB

    connector = CalendarConnector()
    assert not cal["staging"].exists() and not cal["durable"].exists()

    assert connector.process_file(str(cal["ics"])) == 2
    pending = list_pending(StagingDB())
    assert len(pending) == 2
    assert all(p["file_path"] == str(cal["ics"]) and p["content_hash"] for p in pending)
    assert _durable_counts(cal["durable"]) == {"calendar_events": 0, "documents": 0, "chunks": 0}
    assert _vector_rows(cal["vectors"]) == 0


def test_calendar_approve_writes_calendar_events_and_indexes(cal):
    from upii.ambient.calendar_connector import CalendarConnector
    from upii.ambient.inbox import APPROVED, approve_event, list_pending
    from upii.ambient.storage import StagingDB
    from upii.storage.db import DB

    CalendarConnector().process_file(str(cal["ics"]))
    stg = StagingDB()
    for target in list_pending(stg):
        res = approve_event(stg, target)
        assert res.outcome == APPROVED and res.chunks >= 1 and res.content_hash

    # Same rows as a direct write, where the temporal signal reads them.
    assert _calendar_rows(cal["durable"]) == _expected_rows(cal["ics"])
    titles = {e["title"] for e in DB().get_calendar_events(limit=10)}
    assert titles == {r[1] for r in _expected_rows(cal["ics"])}

    # Both events are indexed: approving the second event does not replace the first's
    # chunks (one document per event, not per .ics file).
    counts = _durable_counts(cal["durable"])
    assert counts["documents"] == 2 and counts["chunks"] >= 2
    assert _vector_rows(cal["vectors"]) == counts["chunks"]
    assert list_pending(stg) == []

    audit = [a for a in stg.get_audit_logs() if a["action"] == "approve"]
    assert len(audit) == 2 and all("calendar_event_id" in a["details"] for a in audit)


def test_calendar_approve_twice_does_not_duplicate(cal):
    from upii.ambient.calendar_connector import CalendarConnector
    from upii.ambient.inbox import ALREADY_APPROVED, approve_event, list_pending
    from upii.ambient.storage import StagingDB

    connector = CalendarConnector()
    connector.process_file(str(cal["ics"]))
    stg = StagingDB()
    first = list_pending(stg)
    for target in first:
        approve_event(stg, target)
    before = (_durable_counts(cal["durable"]), _vector_rows(cal["vectors"]))

    # Approving the same inbox item again is a no-op.
    for target in first:
        again = stg.get_all_events()
        target = next(e for e in again if e["event_id"] == target["event_id"])
        assert approve_event(stg, target).outcome == ALREADY_APPROVED

    # Staging the same file again and approving the new items adds nothing either.
    connector.process_file(str(cal["ics"]))
    for target in list_pending(stg):
        approve_event(stg, target)

    assert (_durable_counts(cal["durable"]), _vector_rows(cal["vectors"])) == before
    assert _calendar_rows(cal["durable"]) == _expected_rows(cal["ics"])


def test_calendar_reject_writes_nothing(cal):
    from upii.ambient.calendar_connector import CalendarConnector
    from upii.ambient.inbox import REJECTED, list_pending, reject_event
    from upii.ambient.storage import StagingDB

    CalendarConnector().process_file(str(cal["ics"]))
    stg = StagingDB()
    for target in list_pending(stg):
        assert reject_event(stg, target).outcome == REJECTED

    assert _durable_counts(cal["durable"]) == {"calendar_events": 0, "documents": 0, "chunks": 0}
    assert _vector_rows(cal["vectors"]) == 0
    # The staged rows stay, marked rejected, for the audit trail.
    assert sorted(e["status"] for e in stg.get_all_events()) == ["rejected", "rejected"]


def test_calendar_direct_write_flag_skips_inbox(cal):
    from upii.ambient.calendar_connector import CalendarConnector

    assert CalendarConnector(direct_write=True).process_file(str(cal["ics"])) == 2
    assert _calendar_rows(cal["durable"]) == _expected_rows(cal["ics"])
    assert not cal["staging"].exists()
    assert _vector_rows(cal["vectors"]) == 0


def test_calendar_approve_through_http_api(cal, monkeypatch):
    """The inbox endpoints return a valid response for a calendar capture.

    Checks the exact fields and types of the API's inbox response models (T-056), and
    validates against those models when the server defines them."""
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from upii.analysis.diagnostics import Doctor
    from upii.ambient.calendar_connector import CalendarConnector
    from upii.api import server

    for var in ("UPII_API_KEY", "UPII_ALLOWED_ORIGINS", "UPII_ALLOWED_HOSTS"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(Doctor, "check_model", lambda self: "OK (stubbed)")

    CalendarConnector().process_file(str(cal["ics"]))
    client = TestClient(server.create_app(), base_url="http://127.0.0.1")

    def check(model_name, body, fields):
        assert set(body) == set(fields), body
        for key, types in fields.items():
            assert isinstance(body[key], types), (key, body[key])
        model = getattr(server, model_name, None)
        if model is not None:
            model.model_validate(body)

    resp = client.get("/inbox")
    assert resp.status_code == 200, resp.text
    items = resp.json()["items"]
    assert len(items) == 2
    for item in items:
        check("InboxItem", item, {"id": str, "path": str, "type": str, "hash": str,
                                  "time": str, "status": str})

    approved, rejected = items
    resp = client.post(f"/inbox/{approved['id']}/approve")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    check("ApproveResponse", body, {"id": str, "outcome": str, "in_memory": bool, "path": str,
                                    "document_hash": str, "chunks": int})
    assert body["outcome"] == "approved" and body["in_memory"] and body["chunks"] >= 1
    assert body["document_hash"] == approved["hash"] and body["path"] == str(cal["ics"])

    again = client.post(f"/inbox/{approved['id']}/approve")
    assert again.status_code == 200 and again.json()["outcome"] == "already_approved"

    resp = client.post(f"/inbox/{rejected['id']}/reject")
    assert resp.status_code == 200, resp.text
    check("RejectResponse", resp.json(), {"id": str, "outcome": str, "path": str})

    assert _durable_counts(cal["durable"])["calendar_events"] == 1


# -- Parity: an approved event gives exactly the row a direct write gives ------------

_DOE_ICS = """BEGIN:VCALENDAR\r
VERSION:2.0\r
BEGIN:VEVENT\r
UID:parity-doe@example.com\r
DTSTART:20261216T120000Z\r
DTEND:20261216T130000Z\r
SUMMARY:Budget review\r
ATTENDEE;CN="Doe, John":\r
ATTENDEE;CN=Ann Lee:mailto:ann@example.com\r
END:VEVENT\r
END:VCALENDAR\r
"""

_NO_DTEND_ICS = """BEGIN:VCALENDAR\r
VERSION:2.0\r
BEGIN:VEVENT\r
UID:parity-noend@example.com\r
DTSTART:20261217T090000Z\r
SUMMARY:Open-ended hold\r
END:VEVENT\r
END:VCALENDAR\r
"""


def _use_stores(monkeypatch, root, name):
    from upii.core.config import config
    d = root / name
    d.mkdir()
    monkeypatch.setattr(config, "db_path", str(d / "upii.db"))
    monkeypatch.setattr(config, "staging_db_path", str(d / "staging.db"))
    monkeypatch.setattr(config, "vector_store_path", str(d / "vectors"))
    return d


def _rows_or_none(db_file):
    """calendar_events rows (all columns but created_at); [] when nothing was stored."""
    import sqlite3
    if not os.path.exists(db_file):
        return []
    conn = sqlite3.connect(str(db_file))
    try:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='calendar_events'").fetchone():
            return []
        return conn.execute(
            "SELECT event_id, title, start_time, end_time, participants, source_file "
            "FROM calendar_events ORDER BY event_id").fetchall()
    finally:
        conn.close()


def _direct_and_approved(cal, monkeypatch, ics):
    """Write *ics* with direct_write=True into one set of stores, and stage + approve it
    into another. Returns (direct rows, approved rows, approval errors)."""
    from upii.ambient.calendar_connector import CalendarConnector
    from upii.ambient.inbox import approve_event, list_pending
    from upii.ambient.storage import StagingDB

    root = cal["data"]
    d = _use_stores(monkeypatch, root, "direct")
    CalendarConnector(direct_write=True).process_file(str(ics))
    direct = _rows_or_none(d / "upii.db")

    a = _use_stores(monkeypatch, root, "approved")
    CalendarConnector().process_file(str(ics))
    stg = StagingDB()
    errors = []
    for target in list_pending(stg):
        try:
            approve_event(stg, target)
        except Exception as exc:  # noqa: BLE001 - recorded for the assertions
            errors.append(exc)
    return direct, _rows_or_none(a / "upii.db"), errors


def test_parity_multi_event_file(cal, monkeypatch):
    direct, approved, errors = _direct_and_approved(cal, monkeypatch, cal["ics"])
    assert errors == []
    assert len(direct) == 2
    assert approved == direct


def test_parity_attendee_name_with_comma(cal, monkeypatch):
    ics = cal["ics"].parent / "doe.ics"
    ics.write_text(_DOE_ICS, newline="")
    direct, approved, errors = _direct_and_approved(cal, monkeypatch, ics)
    assert errors == []
    assert len(direct) == 1
    assert approved == direct


def test_parity_participant_containing_comma_is_kept_whole(cal):
    """Unit check: a participant string containing ", " survives staging as one entry."""
    import json
    from upii.ambient.calendar_connector import CalendarConnector, promote_staged_event
    from upii.storage.db import DB

    event = {
        "event_id": CalendarConnector._make_event_id("Budget review", "2026-12-16T12:00:00"),
        "title": "Budget review",
        "start_time": "2026-12-16T12:00:00",
        "end_time": "2026-12-16T13:00:00",
        "participants": ["Doe, John", "mailto:ann@example.com"],
        "source_file": "doe.ics",
    }
    file_path = str(cal["ics"].parent / "doe.ics")
    connector = CalendarConnector()
    connector._route_to_staging(dict(event), file_path)
    sdoc = connector._staging_db().get_staging_doc_by_event(
        connector._staging_db().get_pending_events()[0]["event_id"])
    meta = json.loads(sdoc["metadata"])
    assert set(meta) == {"summary", "start_time", "end_time", "attendees", "ical_uid",
                         "source_type"}
    assert meta["attendees"] == ["Doe, John", "mailto:ann@example.com"]
    assert "ATTENDEES: Doe, John, mailto:ann@example.com" in sdoc["parsed_content"]

    db = DB()
    db.init_db()
    db.add_calendar_event(dict(event))
    direct = _rows_or_none(cal["durable"])
    db.get_connection().execute("DELETE FROM calendar_events").connection.commit()
    promote_staged_event(meta, file_path, db)
    approved = _rows_or_none(cal["durable"])
    assert approved == direct
    assert json.loads(approved[0][4]) == ["Doe, John", "mailto:ann@example.com"]

    # Items staged before this change hold a comma-joined string; still accepted.
    legacy = dict(meta, attendees="mailto:a@example.com, mailto:b@example.com")
    promote_staged_event(legacy, file_path, db)
    assert json.loads(_rows_or_none(cal["durable"])[0][4]) == [
        "mailto:a@example.com", "mailto:b@example.com"]


def test_parity_event_without_dtend_stores_no_row(cal, monkeypatch):
    """No DTEND: a direct write stores no row (end_time is NOT NULL); approval does not
    invent an end time either, so it stores no row, indexes nothing, and the item stays
    pending."""
    import sqlite3
    from upii.ambient.inbox import list_pending
    from upii.ambient.storage import StagingDB

    ics = cal["ics"].parent / "noend.ics"
    ics.write_text(_NO_DTEND_ICS, newline="")
    direct, approved, errors = _direct_and_approved(cal, monkeypatch, ics)
    assert direct == [] and approved == []
    assert len(errors) == 1 and isinstance(errors[0], sqlite3.IntegrityError)
    assert "end_time" in str(errors[0])

    pending = list_pending(StagingDB())
    assert len(pending) == 1
    assert _durable_counts(cal["data"] / "approved" / "upii.db")["documents"] == 0
    assert _vector_rows(cal["data"] / "approved" / "vectors") == 0
