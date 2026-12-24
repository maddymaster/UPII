"""Every API endpoint declares a response model, and the models change no response body.

Runs the same scenario against two apps built from the same create_app():
one as shipped (typed), one with every route's response_model removed (the
handlers' raw output, as on main before the models existed). After masking
values that differ run to run (job ids, timestamps, latency, the temp folder),
the two must return identical JSON. Each real response must also validate
against its declared model.
"""
import hashlib
import json
import time
from unittest.mock import patch

import pytest

pytest.importorskip("fastapi")
from fastapi.routing import APIRoute  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from upii.ambient.storage import StagingDB  # noqa: E402
from upii.analysis.diagnostics import Doctor  # noqa: E402
from upii.analysis.embeddings import Embedder  # noqa: E402
from upii.api import server  # noqa: E402
from upii.api.server import create_app  # noqa: E402
from upii.core.config import config  # noqa: E402

from test_http_api import ALPHA, BETA, GAMMA, FakeModel  # noqa: E402

BASE_URL = "http://127.0.0.1"

# Values that legitimately differ between two runs of the same scenario. They are
# compared by type only, so a model that turned an int into a float would still show.
# /ingest's query_hmac_sha256 hashes the folder path, which differs per run.
VOLATILE_KEYS = {"job_id", "status_url", "started_at", "finished_at", "time", "timestamp",
                 "ingestion_time", "latency_ms", "id", "event_id", "query_hmac_sha256"}


def _sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _setup(base, monkeypatch):
    data = base / "data"
    data.mkdir(parents=True)
    monkeypatch.chdir(data)
    monkeypatch.setattr(config, "db_path", str(data / "upii.db"))
    monkeypatch.setattr(config, "vector_store_path", str(data / "vectors"))
    monkeypatch.setattr(config, "staging_db_path", str(data / "staging.db"))
    notes = base / "notes"
    notes.mkdir()
    (notes / "alpha.md").write_bytes(ALPHA.encode("utf-8"))
    (notes / "beta.md").write_bytes(BETA.encode("utf-8"))
    return notes


@pytest.fixture
def env(tmp_path, monkeypatch):
    for var in ("UPII_API_KEY", "UPII_ALLOWED_ORIGINS", "UPII_ALLOWED_HOSTS",
                "UPII_LLM_PROVIDER", "GEMINI_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(Embedder, "_instance", FakeModel())
    monkeypatch.setattr(Doctor, "check_model", lambda self: "OK (stubbed)")
    monkeypatch.setattr(Doctor, "check_disk", lambda self: "OK (stubbed)")
    monkeypatch.setattr(config, "gemini_api_key", "")
    monkeypatch.setattr(config, "llm_provider", "local")
    return tmp_path, monkeypatch


def _untyped_app():
    """create_app() with every response_model dropped: the handlers' raw output."""
    real_init = APIRoute.__init__

    def init(self, path, endpoint, **kw):
        kw["response_model"] = None
        kw["responses"] = None
        real_init(self, path, endpoint, **kw)

    with patch.object(APIRoute, "__init__", init):
        return create_app()


def _run(app, base, monkeypatch):
    """One pass over all 10 endpoints; returns {step name: (status, json)}."""
    notes = _setup(base, monkeypatch)
    client = TestClient(app, base_url=BASE_URL)
    out = {}

    def rec(name, resp):
        out[name] = (resp.status_code, resp.json())
        return resp.json()

    rec("health", client.get("/health"))
    rec("sources_empty", client.get("/sources"))
    rec("ingest", client.post("/ingest", json={"path": str(notes), "recursive": True}))
    rec("ingest_again", client.post("/ingest", json={"path": str(notes)}))
    accepted = rec("ingest_background", client.post("/ingest", json={"path": str(notes),
                                                                         "background": True}))
    # Wait on the job's own audit row, not by polling over HTTP: every poll is
    # audited, and the number of polls would differ between runs.
    deadline = time.time() + 30
    while time.time() < deadline and not any(
            row["action"] == "job ingest" for row in StagingDB().get_audit_logs(limit=50)):
        time.sleep(0.05)
    rec("ingest_job", client.get(accepted["status_url"]))
    rec("sources", client.get("/sources"))
    rec("search", client.post("/search", json={"query": "Project Alpha kickoff", "limit": 10}))
    rec("ask_no_answer", client.post("/ask", json={"question": "Alpha", "no_answer": True}))
    rec("ask_debug", client.post("/ask", json={"question": "Alpha", "no_answer": True, "debug": True}))
    with patch("upii.analysis.llm.ollama.list", return_value={"models": []}), \
         patch("upii.analysis.llm.ollama.generate",
               return_value={"response": "The kickoff is on Monday [1].",
                             "prompt_eval_count": 120, "eval_count": 9}):
        rec("ask_answered", client.post("/ask", json={"question": "When is the Alpha kickoff?"}))
        min_sim = config.rag_min_similarity
        config.rag_min_similarity = 1.01  # nothing can reach it
        try:
            rec("ask_not_found", client.post("/ask", json={"question": "When is the Alpha kickoff?"}))
        finally:
            config.rag_min_similarity = min_sim
    stg = StagingDB()
    stg.init_db()
    ids = []
    for name, content in (("gamma.txt", GAMMA), ("delta.txt", "Delta capture text.\n")):
        event_id = stg.add_event("created", str(base / name))
        stg.add_staging_doc(event_id, str(base / name), content, _sha(content), {})
        ids.append(event_id)
    rec("inbox", client.get("/inbox"))
    rec("approve", client.post(f"/inbox/{ids[0]}/approve"))
    rec("reject", client.post(f"/inbox/{ids[1]}/reject"))
    rec("audit", client.get("/audit?limit=500"))
    return out


def _mask(value, root):
    if isinstance(value, dict):
        return {k: (f"<{type(v).__name__}>" if k in VOLATILE_KEYS and v is not None else _mask(v, root))
                for k, v in value.items()}
    if isinstance(value, list):
        return [_mask(v, root) for v in value]
    if isinstance(value, str):
        return value.replace(str(root), "<ROOT>").replace("\\", "/")
    return value


# Endpoint step -> response model name in upii.api.server.
MODELS = {
    "health": "HealthResponse",
    "sources_empty": "SourcesResponse",
    "sources": "SourcesResponse",
    "ingest": "IngestResponse",
    "ingest_again": "IngestResponse",
    "ingest_background": "IngestAccepted",
    "ingest_job": "IngestJob",
    "search": "SearchResponse",
    "ask_no_answer": "AskResponse",
    "ask_debug": "AskResponse",
    "ask_answered": "AskResponse",
    "ask_not_found": "AskResponse",
    "inbox": "InboxResponse",
    "approve": "ApproveResponse",
    "reject": "RejectResponse",
    "audit": "AuditResponse",
}


@pytest.fixture
def typed_run(env):
    tmp, monkeypatch = env
    return tmp, _run(create_app(), tmp / "typed", monkeypatch)


def test_every_route_declares_a_response_model():
    app = create_app()
    routes = [r for r in app.routes if isinstance(r, APIRoute)]
    assert len(routes) == 10
    for r in routes:
        assert r.response_model is not None, r.path
    spec = app.openapi()
    for path, methods in spec["paths"].items():
        for method, op in methods.items():
            schema = op["responses"]["200"]["content"]["application/json"]["schema"]
            assert schema != {}, f"{method.upper()} {path} has an untyped 200 response"
    accepted = spec["paths"]["/ingest"]["post"]["responses"]["202"]
    assert accepted["content"]["application/json"]["schema"] != {}


def test_each_real_response_validates_against_its_model(typed_run):
    _, out = typed_run
    assert set(out) == set(MODELS)
    for step, (status, body) in out.items():
        model = getattr(server, MODELS[step])
        assert status == (202 if step == "ingest_background" else 200), (step, body)
        model.model_validate(body)  # raises on a missing, extra or mistyped field


def test_health_model_covers_embedding_check_and_answer_model(typed_run):
    _, out = typed_run
    body = out["health"][1]
    assert "embedding" in body["checks"]
    assert set(body["answer_model"]) == {"default", "configured_provider", "local", "remote"}
    parsed = server.HealthResponse.model_validate(body)
    assert parsed.checks["embedding"].status == body["checks"]["embedding"]["status"]
    assert parsed.answer_model.remote.key_configured is False


def test_ask_model_covers_not_found_and_usage(typed_run):
    _, out = typed_run
    answered = out["ask_answered"][1]
    assert answered["found"] is True
    assert answered["usage"] == {"input_tokens": 120, "output_tokens": 9,
                                 "latency_ms": answered["usage"]["latency_ms"],
                                 "model": config.llm_model, "estimated": False}
    nf = out["ask_not_found"][1]
    assert nf["found"] is False and nf["sources"] == [] and nf["usage"] is None
    assert nf["model"] is None and "detail" in nf
    for body in (answered, nf):
        server.AskResponse.model_validate(body)
    # Optional keys stay absent when the handler leaves them out.
    assert "detail" not in answered
    assert all("scores" not in s for s in out["ask_no_answer"][1]["sources"])
    assert all("scores" in s and "similarity" in s for s in out["ask_debug"][1]["sources"])


def test_models_change_no_response_body(env):
    tmp, monkeypatch = env
    typed = _run(create_app(), tmp / "a", monkeypatch)
    raw = _run(_untyped_app(), tmp / "b", monkeypatch)
    assert set(typed) == set(raw)
    for step in typed:
        t_status, t_body = typed[step]
        r_status, r_body = raw[step]
        assert t_status == r_status, step
        if step == "inbox":
            # Same-second captures have no fixed order (events are sorted by
            # detected_at, 1 s resolution, with no tie-break), so compare as a set.
            t_body = {"items": sorted(t_body["items"], key=lambda i: i["path"])}
            r_body = {"items": sorted(r_body["items"], key=lambda i: i["path"])}
        t = json.dumps(_mask(t_body, tmp / "a"), sort_keys=True)
        r = json.dumps(_mask(r_body, tmp / "b"), sort_keys=True)
        assert t == r, f"{step}: typed body differs from the handler's raw output\n{t}\n{r}"


# --- /audit: details is whatever JSON the row holds ---------------------------

# Raw details values as stored in staging audit_logs, and what /audit returns for
# each (the handler's json.loads, with "{}" for an empty value). A bare number is
# left out: the column's NUMERIC affinity stores it as an integer and the handler's
# json.loads raises on it, on main as well (a handler bug, outside this change).
AUDIT_DETAILS = [
    ("null", None),
    ("[1, 2]", [1, 2]),
    ('"text"', "text"),
    ('{"k": "v"}', {"k": "v"}),
    ("", {}),  # empty string: json.loads("") fails → returns {} (matches main)
]


def _audit_body(app, base, monkeypatch):
    import sqlite3

    _setup(base, monkeypatch)
    stg = StagingDB()
    stg.init_db()
    conn = sqlite3.connect(config.staging_db_path)
    for i, (raw, _) in enumerate(AUDIT_DETAILS):
        conn.execute("INSERT INTO audit_logs (audit_id, source_name, action, details, timestamp) "
                     "VALUES (?, ?, ?, ?, ?)",
                     (f"a{i}", "test", "row", raw, f"2026-12-14 10:00:0{i}"))
    conn.commit()
    conn.close()
    resp = TestClient(app, base_url=BASE_URL).get("/audit?limit=500")
    return resp.status_code, resp.json()


def test_audit_returns_non_object_details_as_stored(env):
    tmp, monkeypatch = env
    typed = _audit_body(create_app(), tmp / "typed", monkeypatch)
    raw = _audit_body(_untyped_app(), tmp / "raw", monkeypatch)
    assert typed[0] == 200, typed[1]
    assert raw[0] == 200
    assert typed[1] == raw[1]
    got = {e["id"]: e["details"] for e in typed[1]["entries"]}
    assert got == {f"a{i}": want for i, (_, want) in enumerate(AUDIT_DETAILS)}
    server.AuditResponse.model_validate(typed[1])


# --- 422: the declared body is the real one ------------------------------------

OPS_WITH_422 = [("post", "/ingest"), ("get", "/ingest/jobs/{job_id}"),
                ("post", "/inbox/{event_id}/approve"), ("post", "/inbox/{event_id}/reject"),
                ("post", "/search"), ("post", "/ask"), ("get", "/audit")]


def _declared_422(spec, method, path):
    import jsonschema

    schema = spec["paths"][path][method]["responses"]["422"]["content"]["application/json"]["schema"]
    root = {"components": spec["components"], **schema}

    def check(body):
        jsonschema.validate(body, root)
    return check


def test_422_is_declared_as_the_error_body_everywhere():
    spec = create_app().openapi()
    text = json.dumps(spec)
    assert "HTTPValidationError" not in text and '"ValidationError"' not in text
    declared = sorted((m, p) for p, ms in spec["paths"].items()
                      for m, op in ms.items() if "422" in op["responses"])
    assert declared == sorted(OPS_WITH_422)
    for method, path in OPS_WITH_422:
        check = _declared_422(spec, method, path)
        check({"error": "validation_error", "detail": "x"})
        for bad in ({"detail": [{"loc": ["body"], "msg": "m", "type": "t"}]},
                    {"error": "validation_error"},
                    {"error": "validation_error", "detail": ["not", "a", "string"]}):
            with pytest.raises(Exception):
                check(bad)


def test_live_422_bodies_validate_against_the_declared_schema(env):
    tmp, monkeypatch = env
    _setup(tmp, monkeypatch)
    app = create_app()
    spec = app.openapi()
    client = TestClient(app, base_url=BASE_URL)
    empty = tmp / "nothing_supported"
    empty.mkdir()
    (empty / "image.bin").write_bytes(b"\x00\x01")
    cases = [
        ("post", "/search", client.post("/search", json={"limit": 5}), "validation_error"),
        ("post", "/ask", client.post("/ask", json={"question": ""}), "validation_error"),
        ("get", "/audit", client.get("/audit?limit=0"), "validation_error"),
        ("post", "/ingest", client.post("/ingest", json={}), "validation_error"),
        ("post", "/ingest", client.post("/ingest", json={"path": str(empty)}), "no_supported_files"),
    ]
    for method, path, resp, code in cases:
        assert resp.status_code == 422, (path, resp.text)
        body = resp.json()
        assert body["error"] == code and isinstance(body["detail"], str), body
        _declared_422(spec, method, path)(body)


# --- a response that breaks its model: generic 500, no content in body or log --

SECRET = "SECRET-PASSAGE alpha kickoff is on Monday"
SECRETVALUE = "SECRETVALUE-7f3a"


def _break_scores(monkeypatch):
    """Make every result's scores break the Scores model, carrying the passage text."""
    from types import SimpleNamespace

    from upii.analysis.search import SearchEngine

    fake = SimpleNamespace(text=SECRET, doc_hash="d1", chunk_hash="c1", similarity=0.9,
                           score=0.9, signals={})
    monkeypatch.setattr(SearchEngine, "search",
                        lambda self, q, limit=10, min_similarity=None: [fake])
    monkeypatch.setattr(server, "_scores", lambda r: {"leak": r.text})


@pytest.mark.parametrize("path,body,loc", [
    ("/search", {"query": "alpha"}, "response.results.0.scores"),
    ("/ask", {"question": "alpha", "no_answer": True, "debug": True},
     "response.sources.0.scores"),
])
def test_response_model_mismatch_is_a_generic_500(env, caplog, path, body, loc):
    import logging

    tmp, monkeypatch = env
    _setup(tmp, monkeypatch)
    _break_scores(monkeypatch)
    app = create_app()
    caplog.set_level(logging.DEBUG)
    # The default client re-raises any exception that escapes to the server; with the
    # dedicated handler nothing escapes, so uvicorn has no traceback to log.
    resp = TestClient(app, base_url=BASE_URL).post(path, json=body)
    assert resp.status_code == 500
    out = resp.json()
    server.ErrorBody.model_validate(out)
    assert out["error"] == "internal_error"
    # The dict key "leak" on Scores is replaced by <key>; the model field names are kept.
    assert loc + ".<key>" in out["detail"] and loc + ".semantic" in out["detail"]
    assert SECRET not in resp.text and "input" not in resp.text and "leak'" not in resp.text
    logged = "\n".join(r.getMessage() + (logging.Formatter().formatException(r.exc_info)
                                          if r.exc_info else "") for r in caplog.records)
    assert SECRET not in logged
    assert any(r.name == "upii.api" and loc in r.getMessage() for r in caplog.records)


def test_model_info_for_gemini_and_mock_validates():
    from upii.analysis.llm import LocalLLM

    with patch.object(config, "gemini_api_key", "test-key-not-used"):
        gemini = LocalLLM(provider="remote")
    info = gemini.model_info()
    assert info["provider"] == "gemini" and info["location"] == "remote"
    server.ModelInfo.model_validate(info)

    with patch("upii.analysis.llm.ollama.list", side_effect=ConnectionError("down")):
        mock = LocalLLM(provider="local")
    assert mock.is_mock
    info = mock.model_info()
    assert info == {"name": "mock", "provider": "mock", "location": "local"}
    server.ModelInfo.model_validate(info)


# --- a dict-key marker in response body or log never leaks --------------------

def _break_scores_with_key(monkeypatch):
    """Make every result's scores carry SECRETVALUE as a dict key, triggering a mismatch."""
    from types import SimpleNamespace

    from upii.analysis.search import SearchEngine

    fake = SimpleNamespace(text=SECRET, doc_hash="d1", chunk_hash="c1", similarity=0.9,
                           score=0.9, signals={"semantic": 0.5, "temporal": 0.3, "relational": 0.2})
    monkeypatch.setattr(SearchEngine, "search",
                        lambda self, q, limit=10, min_similarity=None: [fake])
    monkeypatch.setattr(server, "_scores", lambda r: {SECRETVALUE: 0.5})


def test_scores_extra_key_not_in_body_or_log(env, caplog):
    import logging

    tmp, monkeypatch = env
    _setup(tmp, monkeypatch)
    _break_scores_with_key(monkeypatch)
    app = create_app()
    caplog.set_level(logging.DEBUG)
    resp = TestClient(app, base_url=BASE_URL).post("/search", json={"query": "alpha", "limit": 1})
    assert resp.status_code == 500
    body = resp.json()
    server.ErrorBody.model_validate(body)
    # Exact sanitised location must appear in both detail and log.
    expected_loc = "response.results.0.scores.<key>"
    assert expected_loc in body["detail"] and SECRETVALUE not in body["detail"]
    assert SECRETVALUE not in resp.text
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert SECRETVALUE not in logged
    assert any(r.name == "upii.api" and expected_loc in r.getMessage() for r in caplog.records)


def test_ask_debug_scores_extra_key_not_in_body_or_log(env, caplog):
    import logging

    tmp, monkeypatch = env
    _setup(tmp, monkeypatch)
    _break_scores_with_key(monkeypatch)
    app = create_app()
    caplog.set_level(logging.DEBUG)
    resp = TestClient(app, base_url=BASE_URL).post("/ask", json={
        "question": "alpha", "no_answer": True, "debug": True})
    assert resp.status_code == 500
    body = resp.json()
    server.ErrorBody.model_validate(body)
    expected_loc = "response.sources.0.scores.<key>"
    assert expected_loc in body["detail"] and SECRETVALUE not in body["detail"]
    assert SECRETVALUE not in resp.text
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert SECRETVALUE not in logged
    assert any(r.name == "upii.api" and expected_loc in r.getMessage() for r in caplog.records)


def _break_weights_with_key(monkeypatch):
    """Make SearchResponse.weights carry SECRETVALUE as a dict key whose value cannot coerce to float."""
    monkeypatch.setattr(server.config, "fusion_weights", lambda: {SECRETVALUE: "not-a-float"})


def test_weights_extra_key_not_in_body_or_log(env, caplog):
    import logging

    tmp, monkeypatch = env
    _setup(tmp, monkeypatch)
    _break_weights_with_key(monkeypatch)
    app = create_app()
    caplog.set_level(logging.DEBUG)
    resp = TestClient(app, base_url=BASE_URL).post("/search", json={"query": "alpha", "limit": 1})
    assert resp.status_code == 500
    body = resp.json()
    server.ErrorBody.model_validate(body)
    expected_loc = "response.weights.<key>"
    assert expected_loc in body["detail"] and SECRETVALUE not in body["detail"]
    assert SECRETVALUE not in resp.text
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert SECRETVALUE not in logged
    assert any(r.name == "upii.api" and expected_loc in r.getMessage() for r in caplog.records)


# --- Items 2+3+4: _response_location edge-case tests (T-095) --------------------

from pydantic import BaseModel  # noqa: E402
from typing import Any  # noqa: E402


class DictModel(BaseModel):
    """A model with a plain dict field for testing int-key locations."""
    weights: dict[str, float] = {}


class DictAnyModel(BaseModel):
    """A model with an Any field — open data path (unresolvable)."""
    extra: Any = None


def test_int_dict_key_becomes_key_placeholder():
    """Item 2+4: an integer that is a dict key (not list index) must become <key>.

    Current bug: _response_location appends str(int_key) before <key>, leaking '42'.
    """
    from upii.api.server import _response_location
    loc = ("response", "weights", 42)
    result = _response_location(loc, DictModel)
    assert "<key>" in result, f"expected <key> for dict int-key, got: {result}"
    assert "42" not in result, f"int key leaked as '42': {result}"


def test_deep_response_key_is_sanitized():
    """Item 3+4: the string 'response' must be kept only at index 0 (the pydantic root).

    Current bug: any 'response' anywhere in the path is kept, even deep inside a dict.
    """
    from upii.api.server import _response_location
    loc = ("response", "extra", "response", "nested")
    result = _response_location(loc, DictAnyModel)
    response_indices = [i for i, p in enumerate(result) if p == "response"]
    assert len(response_indices) == 1 and response_indices[0] == 0, \
        f"deep 'response' kept at index {response_indices}: {result}"


def _location_failure(env, caplog, breaker):
    import logging

    tmp, monkeypatch = env
    _setup(tmp, monkeypatch)
    breaker(monkeypatch)  # puts SECRETVALUE into the failing loc

    def bad_location(loc, model):
        raise RuntimeError("corrupted location")

    with patch("upii.api.server._response_location", bad_location):
        caplog.set_level(logging.DEBUG)
        return TestClient(create_app(), base_url=BASE_URL).post(
            "/search", json={"query": "alpha", "limit": 1})


@pytest.mark.parametrize("breaker", [_break_weights_with_key, _break_scores_with_key])
def test_location_helper_failure_logs_no_values_and_no_traceback(env, caplog, breaker):
    """Items 1 and 4: if _response_location raises, the log gets a fixed line only.

    The raw loc holds the secret dict key, and the helper's exception is chained to the
    validation error, so a traceback would carry the failing values too.
    """
    import logging

    resp = _location_failure(env, caplog, breaker)
    assert resp.status_code == 500
    body = resp.json()
    server.ErrorBody.model_validate(body)
    assert body["error"] == "internal_error"
    assert body["detail"].startswith(
        "Response did not match its declared model at: <location> (ref: ")
    assert SECRETVALUE not in resp.text
    for r in caplog.records:  # the message and any traceback
        text = r.getMessage()
        if r.exc_info:
            text += logging.Formatter().formatException(r.exc_info)
        assert SECRETVALUE not in text and SECRET not in text, r.getMessage()
    api = [r for r in caplog.records if r.name == "upii.api"]
    assert api and not any(r.exc_info for r in api)
    assert any("Could not work out a field location" in r.getMessage() for r in api)
