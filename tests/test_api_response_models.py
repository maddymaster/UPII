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
# /ingest's query_sha256 hashes the folder path, which differs per run.
VOLATILE_KEYS = {"job_id", "status_url", "started_at", "finished_at", "time", "timestamp",
                 "ingestion_time", "latency_ms", "id", "event_id", "query_sha256"}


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
    ("", {}),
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
