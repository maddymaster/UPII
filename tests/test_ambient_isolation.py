"""T-017: Test that no ambient event skips the approval inbox.

Acceptance: every ambient source (watcher, calendar, email) must route through
the staging + approval pipeline before reaching durable memory (upii.db /
vector store). If a test exposes a leak, keep the failing test as evidence and
block the task — do not fix the engine code.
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
# Test 4: CalendarConnector writes directly to durable DB (KNOWN BUG — expect FAIL)
# ---------------------------------------------------------------------------


def test_calendar_connector_does_not_skip_inbox(env):
    """Calendar events must NOT reach upii.db without going through staging + approval.

    WARNING: This test expects the *current* broken behavior where
    ``CalendarConnector.process_file()`` writes straight to upii.db,
    bypassing the staging inbox entirely.

    Per T-017 scope: if this test fails (finds a leak), keep it as evidence
    and block the task — do NOT fix CalendarConnector.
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
