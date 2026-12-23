"""T-100: every API error path and every /health failure returns a fixed message plus
"(ref: <8 hex>)", with no exception text, path or hostname anywhere in the response body;
the exception is logged locally with logger.exception and the same ref.

Each test raises an exception (or sends input) carrying sentinel strings: a fake path, a
fake hostname and a fake passage. None may appear anywhere in the response text. The ref
in the body must match the ref in exactly one log record, and that record must carry the
exception (its traceback holds the sentinels: they go to the local log, not the client).
"""
import json
import logging
import re
import sqlite3
import time
from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from upii.analysis import diagnostics  # noqa: E402
from upii.analysis.diagnostics import Doctor  # noqa: E402
from upii.analysis.embeddings import Embedder  # noqa: E402
from upii.api.server import create_app  # noqa: E402
from upii.core.config import config  # noqa: E402
from upii.core.errors import ModelError  # noqa: E402

from test_http_api import BASE_URL, FakeModel, _notes  # noqa: E402

SENT_PATH = "/srv/SENTINEL_PATH/private-notes.md"
SENT_HOST = "sentinel-host.internal:11434"
SENT_PASSAGE = "SENTINEL_PASSAGE the board meets in secret"
SENTINELS = (SENT_PATH, "SENTINEL_PATH", SENT_HOST, "sentinel-host", SENT_PASSAGE, "SENTINEL_PASSAGE")
SECRET = f"failed reading {SENT_PATH} via {SENT_HOST}: {SENT_PASSAGE}"
REF = re.compile(r"\(ref: ([0-9a-f]{8})\)$")


@pytest.fixture
def ws(tmp_path, monkeypatch, caplog):
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.chdir(data)
    for var in ("UPII_API_KEY", "UPII_ALLOWED_ORIGINS", "UPII_ALLOWED_HOSTS",
                "UPII_LLM_PROVIDER", "GEMINI_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(Embedder, "_instance", FakeModel())
    monkeypatch.setattr(config, "db_path", str(data / "upii.db"))
    monkeypatch.setattr(config, "vector_store_path", str(data / "vectors"))
    monkeypatch.setattr(config, "staging_db_path", str(data / "staging.db"))
    monkeypatch.setattr(config, "gemini_api_key", "")
    monkeypatch.setattr(config, "llm_provider", "local")
    caplog.set_level(logging.INFO)
    return tmp_path


def client(**kw):
    return TestClient(create_app(), base_url=BASE_URL, **kw)


def no_sentinels(text: str) -> None:
    for s in SENTINELS:
        assert s not in text, f"{s!r} leaked into the response: {text}"


def ref_of(detail: str) -> str:
    m = REF.search(detail)
    assert m, f"no (ref: <8 hex>) at the end of {detail!r}"
    return m.group(1)


def logged(caplog, ref: str, *, exception: bool = True, level: int = logging.ERROR) -> str:
    """The one log record carrying ``ref``; returns its traceback text ('' if none)."""
    recs = [r for r in caplog.records if f"(ref: {ref})" in r.getMessage()]
    assert len(recs) == 1, [r.getMessage() for r in caplog.records]
    rec = recs[0]
    assert rec.levelno == level
    if not exception:
        assert not rec.exc_info
        return ""
    assert rec.exc_info and rec.exc_info[1] is not None, "logged without the exception"
    return logging.Formatter().formatException(rec.exc_info)


def check_error(resp, caplog, status: int, code: str, message: str, *, cause: bool) -> str:
    no_sentinels(resp.text)
    body = resp.json()
    assert resp.status_code == status and set(body) == {"error", "detail"}, body
    assert body["error"] == code
    assert body["detail"] == f"{message} (ref: {ref_of(body['detail'])})"
    ref = ref_of(body["detail"])
    tb = logged(caplog, ref)
    if cause:
        assert SENT_PASSAGE in tb and SENT_HOST in tb, "the exception text is not in the log"
    return ref


# -- API error handlers ------------------------------------------------------------
def boom(*_a, **_kw):
    raise RuntimeError(SECRET)


def test_retrieval_failed_on_search_and_ask(ws, monkeypatch, caplog):
    from upii.analysis.search import SearchEngine
    monkeypatch.setattr(SearchEngine, "search", boom)
    c = client()
    check_error(c.post("/search", json={"query": "board"}), caplog, 500, "retrieval_failed",
                "Search failed.", cause=True)
    check_error(c.post("/ask", json={"question": "board", "no_answer": True}), caplog, 500,
                "retrieval_failed", "Search failed.", cause=True)


def test_model_unavailable(ws, monkeypatch, caplog):
    import upii.analysis.llm as llm_mod

    def no_model(*_a, **_kw):
        raise ModelError(SECRET)
    monkeypatch.setattr(llm_mod, "LocalLLM", no_model)
    check_error(client().post("/ask", json={"question": "q", "local_only": False}), caplog, 503,
                "model_unavailable", "The answer model is not available.", cause=True)


class FakeLLM:
    def __init__(self, *_a, is_mock=False, fail=False, **_kw):
        self.is_mock, self.fail = is_mock, fail
        self.use_gemini, self.gemini_model = False, "unused"

    def answer(self, question, results):
        if self.fail:
            raise RuntimeError(SECRET)
        return {"answer": "x"}


def _ingested(ws, monkeypatch):
    c = client()
    assert c.post("/ingest", json={"path": str(_notes(ws))}).status_code == 200
    monkeypatch.setattr(config, "rag_min_similarity", -1.0)  # every passage qualifies
    return c


def test_generation_failed(ws, monkeypatch, caplog):
    import upii.analysis.llm as llm_mod
    c = _ingested(ws, monkeypatch)
    monkeypatch.setattr(llm_mod, "LocalLLM", lambda *a, **k: FakeLLM(fail=True))
    check_error(c.post("/ask", json={"question": "Alpha kickoff"}), caplog, 500,
                "generation_failed", "Answer generation failed.", cause=True)


def test_local_model_unavailable_names_no_model(ws, monkeypatch, caplog):
    import upii.analysis.llm as llm_mod
    monkeypatch.setattr(config, "llm_model", "SENTINEL_PASSAGE-model")
    monkeypatch.setattr(llm_mod, "LocalLLM", lambda *a, **k: FakeLLM(is_mock=True))
    check_error(client().post("/ask", json={"question": "q"}), caplog, 503, "local_model_unavailable",
                "No local answer model: Ollama is not reachable. "
                "Start Ollama, or send no_answer=true for retrieval only.", cause=False)


def test_path_not_found_does_not_echo_the_path(ws, caplog):
    check_error(client().post("/ingest", json={"path": SENT_PATH}), caplog, 400, "path_not_found",
                "Path does not exist on the server.", cause=False)


def test_no_supported_files_does_not_show_the_server_path(ws, caplog):
    empty = ws / "SENTINEL_PATH"
    empty.mkdir()
    check_error(client().post("/ingest", json={"path": str(empty)}), caplog, 422,
                "no_supported_files",
                "No supported files (.md, .txt, .pdf; .mbox only by direct path) at that path.",
                cause=False)


def test_unknown_job_and_event_ids_are_not_echoed(ws, caplog):
    c = client()
    check_error(c.get("/ingest/jobs/SENTINEL_PATH"), caplog, 404, "job_not_found",
                "No such ingest job (jobs are kept in memory until restart).", cause=False)
    check_error(c.post("/inbox/SENTINEL_PATH/approve"), caplog, 404, "event_not_found",
                "No inbox event with that id.", cause=False)


def test_unauthorized(ws, monkeypatch, caplog):
    monkeypatch.setenv("UPII_API_KEY", "k")
    check_error(client().get("/health"), caplog, 401, "unauthorized",
                "Missing or invalid X-API-Key header", cause=False)


def test_http_errors(ws, caplog):
    c = client()
    check_error(c.get("/SENTINEL_PATH"), caplog, 404, "not_found", "Not found.", cause=False)
    check_error(c.get("/search"), caplog, 405, "method_not_allowed", "Method not allowed.", cause=False)


def test_validation_error_echoes_nothing(ws, caplog):
    resp = client().post("/search", json={"query": SENT_PASSAGE, "limit": SENT_PATH})
    check_error(resp, caplog, 422, "validation_error", "The request failed validation.", cause=False)


def test_unhandled_error(ws, monkeypatch, caplog):
    import upii.ambient.inbox as inbox
    monkeypatch.setattr(inbox, "list_pending", boom)
    check_error(client(raise_server_exceptions=False).get("/inbox"), caplog, 500, "internal_error",
                "Internal error.", cause=True)


def test_response_mismatch_keeps_locations_adds_ref_and_logs_no_values(ws, monkeypatch, caplog):
    # T-056 behaviour kept (decision of 23 Dec): sanitized locations, logger.error, no values.
    import upii.ambient.inbox as inbox
    monkeypatch.setattr(inbox, "list_pending", lambda stg: [{
        "event_id": 1, "file_path": SENT_PATH, "event_type": "created",
        "content_hash": SENT_PASSAGE, "detected_at": "t", "status": "pending"}])
    resp = client().get("/inbox")
    no_sentinels(resp.text)
    body = resp.json()
    assert resp.status_code == 500 and body["error"] == "internal_error"
    assert body["detail"].startswith("Response did not match its declared model at: ")
    ref = ref_of(body["detail"])
    logged(caplog, ref, exception=False)
    for r in caplog.records:
        no_sentinels(r.getMessage())


# -- ingest: both run_job paths and on_error ---------------------------------------------
def _wait(c, job_id):
    for _ in range(200):
        job = c.get(f"/ingest/jobs/{job_id}").json()
        if job["status"] != "running":
            return job
        time.sleep(0.05)
    pytest.fail("job did not finish")


def _check_job(c, resp, caplog, code, message, cause, root):
    assert resp.status_code == 202
    job = _wait(c, resp.json()["job_id"])
    # The job record's own "path" field is the folder the client sent (paths in success
    # bodies are T-101's scope); every other field, the error included, may carry no
    # sentinel. Checked on the parsed body: JSON escapes Windows backslashes, so the raw
    # text never contains str(root) there.
    assert job["path"] == str(root)
    rest = {k: v for k, v in job.items() if k != "path"}
    no_sentinels(json.dumps(rest))
    no_sentinels(json.dumps(job["error"]))
    assert job["status"] == "failed" and set(job["error"]) == {"error", "detail"}
    assert job["error"]["error"] == code
    ref = ref_of(job["error"]["detail"])
    assert job["error"]["detail"] == f"{message} (ref: {ref})"
    tb = logged(caplog, ref)
    if cause:
        assert SENT_PASSAGE in tb


def test_job_failure_from_an_exception(ws, monkeypatch, caplog):
    import upii.ingestion.pipeline as pipeline
    monkeypatch.setattr(pipeline, "ingest_documents", boom)
    c = client()
    notes = _notes(ws)
    _check_job(c, c.post("/ingest", json={"path": str(notes), "background": True}), caplog,
               "ingest_failed", "Ingest failed.", cause=True, root=notes)


def test_job_failure_from_an_api_error(ws, caplog):
    empty = ws / "SENTINEL_PATH"
    empty.mkdir()
    c = client()
    _check_job(c, c.post("/ingest", json={"path": str(empty), "background": True}), caplog,
               "no_supported_files",
               "No supported files (.md, .txt, .pdf; .mbox only by direct path) at that path.",
               cause=False, root=empty)


def test_on_error_for_an_ingest_file(ws, monkeypatch, caplog):
    import upii.ingestion.pipeline as pipeline

    def fail_each(docs, *_a, on_error=None, **_kw):
        for d in docs:
            try:
                raise RuntimeError(SECRET)
            except RuntimeError as exc:
                on_error(d, exc)
    monkeypatch.setattr(pipeline, "ingest_documents", fail_each)
    resp = client().post("/ingest", json={"path": str(_notes(ws))})
    assert resp.status_code == 200
    body = resp.json()
    # The files' own "path" fields and the top-level "path" stay (T-101 scope); checked on
    # the parsed body so Windows backslash escaping cannot hide or fake a match.
    files = body["files"]
    no_sentinels(json.dumps({k: v for k, v in body.items() if k not in ("path", "files")}))
    no_sentinels(json.dumps([{k: v for k, v in f.items() if k != "path"} for f in files]))
    assert len(files) == 2
    for f in files:
        assert f["status"] == "error"
        ref = ref_of(f["error"])
        assert f["error"] == f"Could not ingest this file. (ref: {ref})"
        assert SENT_PASSAGE in logged(caplog, ref)


# -- /health: the five checks and the model WARN ---------------------------------------------
def health(caplog, check: str, message: str, *, level: str = "FAIL", cause: bool = True,
           log_level: int = logging.ERROR):
    resp = client().get("/health")
    no_sentinels(resp.text)
    c = resp.json()["checks"][check]
    assert c["status"] == level
    ref = ref_of(c["detail"])
    assert c["detail"] == f"{message} (ref: {ref})"
    tb = logged(caplog, ref, exception=cause, level=log_level)
    if cause:
        assert SENT_PASSAGE in tb
    return resp


@pytest.fixture
def stub_model(monkeypatch):
    monkeypatch.setattr(Doctor, "check_model", lambda self: "OK (stubbed)")


def _existing_db(ws):
    open(config.db_path, "wb").close()


def test_health_sqlite_corrupt(ws, monkeypatch, caplog, stub_model):
    from upii.storage.db import DB
    _existing_db(ws)

    def corrupt(self):
        raise sqlite3.DatabaseError(SECRET)
    monkeypatch.setattr(DB, "get_connection", corrupt)
    health(caplog, "sqlite", "database is unreadable or corrupt")


def test_health_sqlite_other_error(ws, monkeypatch, caplog, stub_model):
    from upii.storage.db import DB
    _existing_db(ws)
    monkeypatch.setattr(DB, "get_connection", boom)
    health(caplog, "sqlite", "database check failed")


def test_health_vector_db(ws, monkeypatch, caplog, stub_model):
    (ws / "data" / "vectors").mkdir()
    monkeypatch.setattr(diagnostics.LocalVectorStore, "count", boom)
    health(caplog, "vector_db", "vector store check failed")


def test_health_disk(ws, monkeypatch, caplog, stub_model):
    monkeypatch.setattr(diagnostics.shutil, "disk_usage", boom)
    health(caplog, "disk", "disk check failed")


def test_health_ingestion(ws, monkeypatch, caplog, stub_model):
    from upii.storage.db import DB
    _existing_db(ws)

    class Conn:
        def execute(self, *_a):
            return SimpleNamespace(fetchone=lambda: (1,))

        def cursor(self):
            return SimpleNamespace(execute=boom)

        def close(self):
            pass
    monkeypatch.setattr(DB, "get_connection", lambda self: Conn())
    health(caplog, "ingestion", "ingestion check failed")


def test_health_model_misconfigured(ws, monkeypatch, caplog):
    import upii.analysis.llm as llm_mod

    def bad(*_a, **_kw):
        raise ModelError(SECRET)
    monkeypatch.setattr(llm_mod, "LocalLLM", bad)
    health(caplog, "model", "answer model is not configured correctly")


def test_health_model_connection_error(ws, monkeypatch, caplog):
    import upii.analysis.llm as llm_mod
    monkeypatch.setattr(llm_mod, "LocalLLM", lambda *a, **k: FakeLLM())
    monkeypatch.setattr(diagnostics.ollama, "list", boom)
    health(caplog, "model", "Ollama connection error")


def test_health_model_warn_hides_the_model_list(ws, monkeypatch, caplog):
    import upii.analysis.llm as llm_mod
    monkeypatch.setattr(config, "llm_model", "llama-not-there")
    monkeypatch.setattr(llm_mod, "LocalLLM", lambda *a, **k: FakeLLM())
    monkeypatch.setattr(diagnostics.ollama, "list",
                        lambda: {"models": [{"name": "SENTINEL_PASSAGE:latest"},
                                            {"name": "sentinel-host-model"}]})
    health(caplog, "model", "the configured model is not in Ollama's model list", level="WARN",
           cause=False, log_level=logging.WARNING)
    assert any("SENTINEL_PASSAGE:latest" in r.getMessage() for r in caplog.records)  # in the log


def test_health_remote_model_ok_drops_llm_provider(ws, monkeypatch):
    import upii.analysis.llm as llm_mod
    fake = FakeLLM()
    fake.use_gemini, fake.gemini_model = True, "gemini-test"
    monkeypatch.setattr(llm_mod, "LocalLLM", lambda *a, **k: fake)
    c = client().get("/health").json()["checks"]["model"]
    assert c == {"status": "OK", "detail": "(remote: gemini-test)"}


def test_upii_doctor_text_is_unchanged(ws, monkeypatch):
    # The local CLI keeps the full text: redaction is for the HTTP API only.
    monkeypatch.setattr(diagnostics.shutil, "disk_usage", boom)
    assert Doctor().check_disk() == f"FAIL: {SECRET}"
    import upii.analysis.llm as llm_mod
    fake = FakeLLM()
    fake.use_gemini, fake.gemini_model = True, "gemini-test"
    monkeypatch.setattr(llm_mod, "LocalLLM", lambda *a, **k: fake)
    assert Doctor().check_model() == "OK (remote: gemini-test, llm_provider=remote)"


# -- /health staging check (added to Doctor on main by T-103 after this plan) -------------
def test_health_staging_unreadable(ws, monkeypatch, caplog, stub_model):
    open(config.staging_db_path, "wb").close()
    real_connect = sqlite3.connect

    def bad_connect(target, *a, **kw):
        if str(target).startswith("file:"):
            raise sqlite3.OperationalError(SECRET)
        return real_connect(target, *a, **kw)
    monkeypatch.setattr(diagnostics.sqlite3, "connect", bad_connect)
    health(caplog, "staging", "staging database unreadable")


def test_health_staging_orphans_hide_ids_and_paths(ws, monkeypatch, caplog, stub_model):
    from upii.ambient.storage import StagingDB
    stg = StagingDB()
    stg.init_db()
    stg.add_event("created", SENT_PATH)  # an event with no staged content
    health(caplog, "staging", "orphaned pending events (1); files may be missing staged content",
           level="WARN", cause=False, log_level=logging.WARNING)
    assert any(SENT_PATH in r.getMessage() for r in caplog.records)  # in the log only
