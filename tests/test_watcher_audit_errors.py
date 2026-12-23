"""T-101: watcher error rows in the audit log carry no exception text.

A failed watcher scan is logged locally with logger.exception and an 8-hex ref; the audit
row says "Watcher scan failed. (ref: <ref>)". /audit also serves rows written before the
change (which hold the exception text) as the fixed text: the stored row is not changed,
and `upii audit` on the machine still shows it.
"""
import json
import logging
import re

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

import upii.ambient.watcher as watcher_mod  # noqa: E402
from upii.ambient.storage import StagingDB  # noqa: E402
from upii.ambient.watcher import FileSystemSource  # noqa: E402
from upii.api.server import create_app  # noqa: E402

from test_http_api import BASE_URL, workspace  # noqa: E402,F401

SECRET = "scan failed on /srv/SENTINEL_PATH/notes via sentinel-host.internal:445"
REF = re.compile(r"^Watcher scan failed\. \(ref: ([0-9a-f]{8})\)$")


def _one_failed_cycle(monkeypatch, src):
    def boom():
        raise OSError(SECRET)

    def stop(_seconds):
        src.is_running = False
    src.storage.init_db()
    monkeypatch.setattr(src, "_run_scan_cycle", boom)
    monkeypatch.setattr(watcher_mod.time, "sleep", stop)
    src.watch_paths = ["/does/not/matter"]
    src.is_running = True
    src._loop()


def _error_rows(source):
    return [r for r in StagingDB().get_audit_logs(limit=500)
            if r["source_name"] == source and r["action"] == "error"]


def test_error_row_has_a_fixed_message_and_a_logged_ref(workspace, monkeypatch, caplog):  # noqa: F811
    caplog.set_level(logging.INFO)
    src = FileSystemSource()
    _one_failed_cycle(monkeypatch, src)
    rows = _error_rows(src.name)
    assert len(rows) == 1
    assert "SENTINEL" not in rows[0]["details"] and "sentinel-host" not in rows[0]["details"]
    m = REF.match(json.loads(rows[0]["details"])["error"])
    assert m, rows[0]["details"]
    recs = [r for r in caplog.records if f"(ref: {m.group(1)})" in r.getMessage()]
    assert len(recs) == 1 and recs[0].exc_info and SECRET in str(recs[0].exc_info[1])


def test_audit_serves_an_old_error_row_as_fixed_text(workspace):  # noqa: F811
    stg = StagingDB()
    stg.init_db()
    stg.log_audit(FileSystemSource().name, "error", {"error": SECRET})
    stored = _error_rows(FileSystemSource().name)[0]["details"]
    resp = TestClient(create_app(), base_url=BASE_URL).get("/audit")
    assert "SENTINEL" not in resp.text and "sentinel-host" not in resp.text
    entry = [e for e in resp.json()["entries"] if e["action"] == "error"][0]
    assert entry["details"] == {"error": "Watcher scan failed."}
    assert _error_rows(FileSystemSource().name)[0]["details"] == stored  # not rewritten


def test_audit_serves_a_new_error_row_with_its_ref(workspace, monkeypatch):  # noqa: F811
    src = FileSystemSource()
    _one_failed_cycle(monkeypatch, src)
    resp = TestClient(create_app(), base_url=BASE_URL).get("/audit")
    entry = [e for e in resp.json()["entries"] if e["action"] == "error"][0]
    assert REF.match(entry["details"]["error"])
