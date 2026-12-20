"""T-018: consent UX of the approval inbox.

- Rejecting a staged capture purges what it staged: the parsed content and its
  metadata (only source_type is kept, for provenance). Event, staging row (path,
  content hash, status) and audit log stay. Covered for file captures and calendar
  captures, through the shared inbox code and through `upii inbox --reject`.
- `upii inbox` shows a Source column: "fs" for a file capture, "calendar" for a
  calendar capture, "-" for a deletion or an event with no staged doc. Staged
  metadata that is valid JSON but not an object (null, a list, a string) shows "fs"
  and never crashes the listing.
"""
import io
import json
import os
import shutil
import sqlite3

import pytest
from rich.console import Console

_FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "ambient")


@pytest.fixture
def stores(tmp_path, monkeypatch):
    """Every store in tmp_path; staging initialised."""
    from upii.ambient.storage import StagingDB
    from upii.core.config import config

    monkeypatch.setattr(config, "db_path", str(tmp_path / "upii.db"))
    monkeypatch.setattr(config, "vector_store_path", str(tmp_path / "vectors"))
    monkeypatch.setattr(config, "staging_db_path", str(tmp_path / "staging.db"))
    stg = StagingDB()
    stg.init_db()
    return tmp_path, stg


def _staging_rows(stg, event_id):
    conn = sqlite3.connect(stg.db_path)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM staging_docs WHERE source_event_id = ?", (event_id,))]
    finally:
        conn.close()


def _stage_file(tmp_path, name, text):
    """Stage a file the way the watcher does (real loader, real staging writes)."""
    from upii.ambient.watcher import FileSystemSource

    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    st = os.stat(path)
    FileSystemSource()._handle_change(str(path), "created", st.st_mtime, st.st_size)
    return str(path)


def _event_for(stg, path):
    return next(e for e in stg.get_all_events() if e["file_path"] == path)


def _durable_is_empty(tmp_path):
    db = tmp_path / "upii.db"
    if not db.exists():
        return True
    conn = sqlite3.connect(str(db))
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        return all(conn.execute(f"SELECT COUNT(*) FROM [{t}]").fetchone()[0] == 0
                   for t in ("documents", "chunks", "calendar_events") if t in tables)
    finally:
        conn.close()


# -- Reject purges staging ------------------------------------------------------------


def test_reject_purges_file_capture(stores):
    from upii.ambient.inbox import REJECTED, reject_event

    tmp_path, stg = stores
    path = _stage_file(tmp_path, "secret_note.md",
                       "---\nauthor: Private Person\n---\nPRIVATE-BODY-TEXT about the merger.\n")
    event = _event_for(stg, path)
    before = _staging_rows(stg, event["event_id"])
    assert len(before) == 1 and "PRIVATE-BODY-TEXT" in before[0]["parsed_content"]
    assert json.loads(before[0]["metadata"])["author"] == "Private Person"

    assert reject_event(stg, event).outcome == REJECTED

    [row] = _staging_rows(stg, event["event_id"])
    assert row["parsed_content"] is None
    assert json.loads(row["metadata"]) == {}
    assert row["status"] == "rejected"
    # Kept for the audit trail.
    assert row["file_path"] == path and row["content_hash"] == before[0]["content_hash"]
    assert _event_for(stg, path)["status"] == "rejected"
    assert [a["action"] for a in stg.get_audit_logs()].count("reject") == 1
    # Gone from the database file itself, not only from the row.
    raw = (tmp_path / "staging.db").read_bytes()
    assert b"PRIVATE-BODY-TEXT" not in raw and b"Private Person" not in raw
    assert _durable_is_empty(tmp_path)


def test_reject_purges_calendar_capture(stores):
    from upii.ambient.calendar_connector import CalendarConnector
    from upii.ambient.inbox import REJECTED, list_pending, reject_event

    tmp_path, stg = stores
    ics = tmp_path / "multi.ics"
    shutil.copy(os.path.join(_FIXTURES, "multi.ics"), ics)
    assert CalendarConnector().process_file(str(ics)) == 2
    staged = " ".join(r["parsed_content"] + r["metadata"]
                      for e in list_pending(stg) for r in _staging_rows(stg, e["event_id"]))
    assert "Quarterly Business Review" in staged and "elena.park" in staged

    for event in list_pending(stg):
        assert reject_event(stg, event).outcome == REJECTED
        [row] = _staging_rows(stg, event["event_id"])
        assert row["parsed_content"] is None
        assert json.loads(row["metadata"]) == {"source_type": "calendar"}
        assert row["status"] == "rejected" and row["content_hash"]

    raw = (tmp_path / "staging.db").read_bytes()
    for secret in (b"Quarterly Business Review", b"One-on-One Sync", b"elena.park"):
        assert secret not in raw
    assert _durable_is_empty(tmp_path)


def test_cli_reject_purges_and_says_so(stores, monkeypatch):
    from upii import cli

    tmp_path, stg = stores
    out = io.StringIO()
    monkeypatch.setattr(cli, "console", Console(file=out, width=200))
    path = _stage_file(tmp_path, "cli_note.md", "CLI-REJECT-BODY must be purged.\n")
    event = _event_for(stg, path)

    cli.inbox(approve=None, reject=event["event_id"][:8], list_all=False)

    assert "staged content purged" in out.getvalue()
    [row] = _staging_rows(stg, event["event_id"])
    assert row["parsed_content"] is None and json.loads(row["metadata"]) == {}


def test_rejecting_again_purges_an_item_rejected_before_purging_existed(stores):
    from upii.ambient.inbox import ALREADY_REJECTED, reject_event

    tmp_path, stg = stores
    path = _stage_file(tmp_path, "old.md", "OLD-REJECTED-BODY\n")
    event = _event_for(stg, path)
    # What a reject did before purging: statuses only, content left in place.
    stg.update_event_status(event["event_id"], "rejected")
    stg.update_staging_status(_staging_rows(stg, event["event_id"])[0]["staging_id"], "rejected")

    assert reject_event(stg, _event_for(stg, path)).outcome == ALREADY_REJECTED
    [row] = _staging_rows(stg, event["event_id"])
    assert row["parsed_content"] is None and json.loads(row["metadata"]) == {}


def test_approve_after_reject_promotes_nothing(stores):
    from upii.ambient.inbox import WAS_REJECTED, approve_event, reject_event

    tmp_path, stg = stores
    path = _stage_file(tmp_path, "nope.md", "NOPE-BODY\n")
    reject_event(stg, _event_for(stg, path))
    assert approve_event(stg, _event_for(stg, path)).outcome == WAS_REJECTED
    assert _durable_is_empty(tmp_path)


# -- Source column -----------------------------------------------------------------


def _inbox_rows(cli, monkeypatch, list_all):
    """Run `upii inbox` and return {file name: row cells}."""
    out = io.StringIO()
    # legacy_windows=False: on Windows CI Rich would otherwise draw the table with ASCII
    # box characters, which this parser does not read.
    monkeypatch.setattr(cli, "console", Console(file=out, width=250, legacy_windows=False,
                                                safe_box=False))
    cli.inbox(approve=None, reject=None, list_all=list_all)
    header, rows = None, {}
    assert "┃" in out.getvalue(), out.getvalue()
    for line in out.getvalue().splitlines():
        line = line.strip()
        if line.startswith("┃"):
            header = [c.strip() for c in line.strip("┃").split("┃")]
            continue
        if not line.startswith("│"):
            continue
        cells = [c.strip() for c in line.strip("│").split("│")]
        row = dict(zip(header, cells))
        rows[row["File"]] = row
    return rows


@pytest.mark.parametrize("list_all", [False, True])
def test_inbox_source_column(stores, monkeypatch, list_all):
    from upii import cli
    from upii.ambient.calendar_connector import CalendarConnector

    tmp_path, stg = stores
    _stage_file(tmp_path, "note.md", "A file capture.\n")
    ics = tmp_path / "events.ics"
    shutil.copy(os.path.join(_FIXTURES, "multi.ics"), ics)
    CalendarConnector().process_file(str(ics))
    stg.add_event("deleted", str(tmp_path / "gone.md"))
    stg.add_event("created", str(tmp_path / "nodoc.md"))  # no staging doc
    for name, meta in (("null.md", None), ("list.md", [1, 2]), ("string.md", "calendar")):
        eid = stg.add_event("created", str(tmp_path / name))
        stg.add_staging_doc(eid, str(tmp_path / name), "body", "hash-" + name, meta)

    rows = _inbox_rows(cli, monkeypatch, list_all)

    assert rows["note.md"]["Source"] == "fs"
    assert rows["events.ics"]["Source"] == "calendar"
    assert rows["gone.md"]["Source"] == "-"
    assert rows["nodoc.md"]["Source"] == "-"
    for name in ("null.md", "list.md", "string.md"):
        assert rows[name]["Source"] == "fs"
    if list_all:
        assert all("Status" in r for r in rows.values())


def test_inbox_source_after_reject_keeps_provenance(stores, monkeypatch):
    from upii import cli
    from upii.ambient.calendar_connector import CalendarConnector
    from upii.ambient.inbox import list_pending, reject_event

    tmp_path, stg = stores
    _stage_file(tmp_path, "note.md", "A file capture.\n")
    ics = tmp_path / "events.ics"
    shutil.copy(os.path.join(_FIXTURES, "events.ics"), ics)
    CalendarConnector().process_file(str(ics))
    for event in list_pending(stg):
        reject_event(stg, event)

    rows = _inbox_rows(cli, monkeypatch, list_all=True)
    assert rows["note.md"]["Source"] == "fs" and rows["note.md"]["Status"] == "rejected"
    assert rows["events.ics"]["Source"] == "calendar"
    assert rows["events.ics"]["Preview"] == ""


@pytest.mark.parametrize("raw, expected", [
    (None, "fs"), ("", "fs"), ("null", "fs"), ("[1, 2]", "fs"), ('"calendar"', "fs"),
    ("42", "fs"), ("not json", "fs"), ("{}", "fs"), ('{"source_type": null}', "fs"),
    ('{"source_type": "calendar"}', "calendar"),
])
def test_inbox_source_label(raw, expected):
    from upii.cli import _inbox_source

    assert _inbox_source({"event_type": "created"}, {"metadata": raw}) == expected


def test_inbox_source_label_missing_values():
    from upii.cli import _inbox_source

    assert _inbox_source({"event_type": "deleted"}, None) == "-"
    assert _inbox_source({"event_type": "deleted"}, {"metadata": '{"source_type": "x"}'}) == "-"
    assert _inbox_source({"event_type": "created"}, None) == "-"
