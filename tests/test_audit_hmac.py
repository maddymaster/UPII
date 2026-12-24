"""T-101: the audit query hash is an HMAC-SHA256 with a per-install key.

The key is 32 random bytes in `.upii_audit_key`, beside `.upii_serve.json` in the folder
`upii serve` serves (the working folder once use_data_dir has run), created on first use
with mode 0600. New API audit rows carry `query_hmac_sha256` and no `query_sha256`. Rows
written before the change are left exactly as they are. If the key cannot be created or
read, the row carries no hash at all, never an unsalted one.
"""
import hashlib
import hmac
import json
import os
import stat
import sys
import threading

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from upii.ambient.storage import StagingDB  # noqa: E402
from upii.api.server import create_app  # noqa: E402

from test_http_api import BASE_URL, workspace  # noqa: E402,F401

KEY_FILE = ".upii_audit_key"
QUESTION = "is the board meeting on friday"


def _client():
    return TestClient(create_app(), base_url=BASE_URL)


def _api_rows(action):
    rows = StagingDB().get_audit_logs(limit=500)
    return [json.loads(r["details"]) for r in rows
            if r["source_name"] == "api" and r["action"] == action]


def test_key_is_created_on_first_use_beside_the_serve_file(workspace):  # noqa: F811
    _, data = workspace
    client = _client()
    assert not (data / KEY_FILE).exists()  # not before anything is hashed
    client.post("/search", json={"query": QUESTION})
    key = (data / KEY_FILE).read_bytes()
    assert len(key) == 32


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
def test_key_file_mode_is_0600(workspace):  # noqa: F811
    _, data = workspace
    _client().post("/search", json={"query": QUESTION})
    assert stat.S_IMODE(os.stat(data / KEY_FILE).st_mode) == 0o600


def test_new_rows_carry_the_hmac_and_no_plain_hash(workspace):  # noqa: F811
    _, data = workspace
    _client().post("/search", json={"query": QUESTION})
    key = (data / KEY_FILE).read_bytes()
    row = _api_rows("POST /search")[0]
    assert "query_sha256" not in row
    assert row["query_hmac_sha256"] == hmac.new(key, QUESTION.encode("utf-8"), hashlib.sha256).hexdigest()
    assert row["query_hmac_sha256"] != hashlib.sha256(QUESTION.encode("utf-8")).hexdigest()


def test_the_key_is_reused(workspace):  # noqa: F811
    _, data = workspace
    _client().post("/search", json={"query": QUESTION})
    key = (data / KEY_FILE).read_bytes()
    _client().post("/search", json={"query": QUESTION})  # a new app, as after a restart
    assert (data / KEY_FILE).read_bytes() == key
    a, b = _api_rows("POST /search")[:2]
    assert a["query_hmac_sha256"] == b["query_hmac_sha256"]


def test_another_install_gets_another_value(workspace, tmp_path, monkeypatch):  # noqa: F811
    _, data = workspace
    _client().post("/search", json={"query": QUESTION})
    first = _api_rows("POST /search")[0]["query_hmac_sha256"]
    (data / KEY_FILE).unlink()
    _client().post("/search", json={"query": QUESTION})
    assert _api_rows("POST /search")[0]["query_hmac_sha256"] != first


def test_rows_written_before_the_change_are_unchanged(workspace):  # noqa: F811
    stg = StagingDB()
    stg.init_db()
    old = {"method": "POST", "endpoint": "/ask", "status": 200,
           "query_sha256": hashlib.sha256(b"old question").hexdigest()}
    stg.log_audit("api", "POST /ask", old)
    raw_before = [r for r in stg.get_audit_logs(limit=500) if r["action"] == "POST /ask"]
    _client().post("/search", json={"query": QUESTION})
    raw_after = [r for r in StagingDB().get_audit_logs(limit=500) if r["action"] == "POST /ask"]
    assert raw_after == raw_before
    served = [e for e in _client().get("/audit").json()["entries"] if e["action"] == "POST /ask"]
    assert served[0]["details"] == old


def test_ingest_paths_are_hmaced_too(workspace):  # noqa: F811
    root, data = workspace
    _client().post("/ingest", json={"path": str(root / "missing")})
    row = _api_rows("POST /ingest")[0]
    assert "query_sha256" not in row and len(row["query_hmac_sha256"]) == 64


def test_no_key_means_no_hash_never_a_plain_one(workspace):  # noqa: F811
    _, data = workspace
    (data / KEY_FILE).mkdir()  # the key can be neither created nor read
    resp = _client().post("/search", json={"query": QUESTION})
    assert resp.status_code == 200
    row = _api_rows("POST /search")[0]
    assert "query_sha256" not in row and "query_hmac_sha256" not in row


def test_two_apps_starting_at_once_share_one_key(workspace):  # noqa: F811
    _, data = workspace
    gate, errors = threading.Barrier(2), []

    def hit():
        try:
            c = _client()
            gate.wait()
            c.post("/search", json={"query": QUESTION})
        except Exception as e:  # collected and asserted on below
            errors.append(e)
    threads = [threading.Thread(target=hit) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    a, b = _api_rows("POST /search")[:2]
    assert a["query_hmac_sha256"] == b["query_hmac_sha256"]
