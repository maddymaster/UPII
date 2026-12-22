"""A capture's event and its staged content are written together (T-099).

The watcher and the calendar connector used to write the event row and then, in a second
transaction, the staged document. In between, another reader (the inbox, the HTTP API, a
second process) could see a pending event with no content: approving it then returned
``no_content`` and acknowledged it, so the capture was lost, and rejecting it let the
content arrive afterwards, so a rejected item kept its content.

These tests reproduce that gap deterministically. ``sqlite3`` as seen by
``upii.ambient.storage`` is wrapped so that after every commit to staging.db a probe, on its
own connection, looks for a pending, non-delete event without a staged document and, if it
finds one, approves or rejects it right there, as a user acting at that instant would. With
the two-step write the probe fires and the test fails; with the single transaction it never
does.
"""
import os
import shutil
import sqlite3 as real_sqlite3

import pytest

import upii.ambient.storage as storage_mod
from upii.ambient import inbox
from upii.ambient.storage import StagingDB

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "ambient")


@pytest.fixture
def env(tmp_path, monkeypatch):
    from upii.core.config import config

    monkeypatch.setattr(config, "db_path", str(tmp_path / "upii.db"))
    monkeypatch.setattr(config, "vector_store_path", str(tmp_path / "vectors"))
    monkeypatch.setattr(config, "staging_db_path", str(tmp_path / "staging.db"))
    stg = StagingDB()
    stg.init_db()
    return tmp_path, stg


def _orphans(db_path):
    """Pending, non-delete events that have no staged document, seen on a fresh connection."""
    conn = real_sqlite3.connect(db_path)
    conn.row_factory = real_sqlite3.Row
    try:
        rows = conn.execute(
            """SELECT e.* FROM events e
               WHERE e.status = 'pending' AND e.event_type != 'deleted'
                 AND NOT EXISTS (SELECT 1 FROM staging_docs s WHERE s.source_event_id = e.event_id)"""
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


class _Probe:
    """Runs ``act`` on every orphan event right after each commit to staging.db."""

    def __init__(self, stg, act):
        self.stg, self.act = stg, act
        self.busy = False
        self.outcomes = []  # (event_id, outcome) for each event the probe acted on

    def after_commit(self):
        if self.busy:
            return
        self.busy = True
        try:
            for ev in _orphans(self.stg.db_path):
                self.outcomes.append((ev["event_id"], self.act(self.stg, ev).outcome))
        finally:
            self.busy = False


class _Conn:
    def __init__(self, conn, probe):
        self._conn, self._probe = conn, probe

    def commit(self):
        self._conn.commit()
        self._probe.after_commit()

    def __enter__(self):
        self._conn.__enter__()
        return self

    def __exit__(self, *exc):
        result = self._conn.__exit__(*exc)
        if exc[0] is None:
            self._probe.after_commit()
        return result

    def __getattr__(self, name):
        return getattr(self._conn, name)

    def __setattr__(self, name, value):
        if name in ("_conn", "_probe"):
            object.__setattr__(self, name, value)
        else:
            setattr(self._conn, name, value)


@pytest.fixture
def probe_with(monkeypatch):
    """Install a probe on staging.db commits made through upii.ambient.storage."""
    def install(stg, act):
        probe = _Probe(stg, act)

        class _Sqlite3:
            def __getattr__(self, name):
                return getattr(real_sqlite3, name)

            @staticmethod
            def connect(*a, **k):
                return _Conn(real_sqlite3.connect(*a, **k), probe)

        monkeypatch.setattr(storage_mod, "sqlite3", _Sqlite3())
        return probe
    return install


def _capture_file(tmp_path, name="note.md", text="Staged note about the Kestrel Point lighthouse."):
    from upii.ambient.watcher import FileSystemSource

    path = tmp_path / name
    path.write_text(text)
    st = os.stat(path)
    FileSystemSource()._handle_change(str(path), "created", st.st_mtime, st.st_size)
    return str(path)


def _capture_calendar(tmp_path):
    from upii.ambient.calendar_connector import CalendarConnector

    ics = tmp_path / "multi.ics"
    shutil.copy(os.path.join(FIXTURES, "multi.ics"), ics)
    n = CalendarConnector().process_file(str(ics))
    assert n >= 2
    return str(ics), n


def _staged(stg):
    conn = real_sqlite3.connect(stg.db_path)
    try:
        return conn.execute(
            """SELECT e.event_id, e.status, s.parsed_content FROM events e
               LEFT JOIN staging_docs s ON s.source_event_id = e.event_id"""
        ).fetchall()
    finally:
        conn.close()


# -- the race, approve ----------------------------------------------------------------------
def test_watcher_capture_cannot_be_approved_before_its_content_is_staged(env, probe_with):
    tmp_path, stg = env
    probe = probe_with(stg, inbox.approve_event)
    path = _capture_file(tmp_path)

    assert probe.outcomes == [], (
        f"an approval between the event write and the content write got {probe.outcomes}: "
        "the event was visible before its staged content")
    [(event_id, status, content)] = _staged(stg)
    assert status == "pending" and "Kestrel Point" in content

    # The capture is intact: a normal approval promotes it.
    target = inbox.find_event(stg, event_id)
    assert inbox.approve_event(stg, target).outcome == inbox.APPROVED
    from upii.storage.db import DB
    conn = DB().get_connection()
    try:
        n = conn.execute("SELECT COUNT(*) FROM documents WHERE source_path = ?", (path,)).fetchone()[0]
    finally:
        conn.close()
    assert n == 1


def test_calendar_capture_cannot_be_approved_before_its_content_is_staged(env, probe_with):
    tmp_path, stg = env
    probe = probe_with(stg, inbox.approve_event)
    _, n = _capture_calendar(tmp_path)

    assert probe.outcomes == [], (
        f"an approval between the event write and the content write got {probe.outcomes}")
    rows = _staged(stg)
    assert len(rows) == n
    assert all(status == "pending" and content and content.startswith("SUMMARY:")
               for _, status, content in rows)


# -- the race, reject -----------------------------------------------------------------------
def test_watcher_capture_rejected_at_once_keeps_no_content(env, probe_with):
    tmp_path, stg = env
    probe = probe_with(stg, inbox.reject_event)
    _capture_file(tmp_path)

    assert probe.outcomes == []
    [(_, status, content)] = _staged(stg)
    # Nothing was rejected in a gap, so nothing arrived after a reject: either still pending
    # with its content, or (if a reject had happened) no content left behind.
    assert status == "pending" and content
    assert not [r for r in _staged(stg) if r[1] == "rejected" and r[2]]


def test_calendar_capture_rejected_at_once_keeps_no_content(env, probe_with):
    tmp_path, stg = env
    probe = probe_with(stg, inbox.reject_event)
    _capture_calendar(tmp_path)

    assert probe.outcomes == []
    assert not [r for r in _staged(stg) if r[1] == "rejected" and r[2]]


# -- the single transaction itself ----------------------------------------------------------
def test_add_event_with_staging_doc_writes_both_rows_linked(env):
    _, stg = env
    event_id, staging_id = stg.add_event_with_staging_doc(
        "created", "/notes/a.md", "body text", "hash-a", {"source_type": "fs", "k": [1, 2]})
    [ev] = stg.get_pending_events()
    assert ev["event_id"] == event_id and ev["event_type"] == "created"
    sdoc = stg.get_staging_doc_by_event(event_id)
    assert sdoc["staging_id"] == staging_id
    assert sdoc["parsed_content"] == "body text" and sdoc["content_hash"] == "hash-a"
    assert sdoc["status"] == "review"
    # Stored the same way add_staging_doc stores it.
    eid2 = stg.add_event("created", "/notes/b.md")
    stg.add_staging_doc(eid2, "/notes/b.md", "body text", "hash-a", {"source_type": "fs", "k": [1, 2]})
    assert stg.get_staging_doc_by_event(eid2)["metadata"] == sdoc["metadata"]


def test_add_event_with_staging_doc_keeps_neither_row_when_the_content_insert_fails(env):
    _, stg = env
    with pytest.raises(TypeError):  # metadata that json cannot encode fails the second insert
        stg.add_event_with_staging_doc("created", "/notes/c.md", "body", "hash-c", {"x": object()})
    assert stg.get_all_events() == []
    assert _orphans(stg.db_path) == []
