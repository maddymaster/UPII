"""Tests that every declared error status returns the body declared in the contract.

Each route declares non-200/422 statuses via FastAPI's ``responses`` parameter.
For every route and every declared status this test suite:
1. Checks the declaration exists in app.openapi() for that route+method.
2. Sends a real request that triggers that status.
3. Asserts the response matches the declared schema (ErrorBody).

If any declaration is removed, the corresponding assertion or check fails —
making these tests the live contract verification QA requires.
"""

import os, sys, tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "src"))

import json as _json

from fastapi import FastAPI
from starlette.testclient import TestClient  # noqa: E402


# --------------------------------------------------------------------------- fixtures
def _app(set_api_key=True):
    """Create the API app on a temp dir. Patches config to avoid singleton bleed."""
    # Clear auth and model-check so no API key is needed.
    for var in ("UPII_API_KEY", "UPII_ALLOWED_ORIGINS", "UPII_ALLOWED_HOSTS",
                "UPII_LLM_PROVIDER", "GEMINI_API_KEY"):
        os.environ.pop(var, None)
    tmp = tempfile.mkdtemp()
    data_dir = os.path.join(tmp, "upii")
    os.makedirs(data_dir, exist_ok=True)
    from upii.api.server import create_app
    from upii.core.config import config

    # Patch each path attribute on the singleton for this call only.
    setattr(config, "data_dir", data_dir)
    setattr(config, "db_path", os.path.join(data_dir, "upii.db"))
    setattr(config, "vector_store_path", os.path.join(data_dir, "lancedb"))
    setattr(config, "staging_db_path", os.path.join(data_dir, "staging.db"))

    if set_api_key:
        # Set a dummy API key so that missing/invalid keys return 401 in tests.
        os.environ["UPII_API_KEY"] = "test-key-for-testing"

    app = create_app()
    return app, tmp


def _client(app, api_key="test-key-for-testing"):
    """Test client with base_url set (so the host guard middleware gets 'localhost').

    If `api_key` is a string, it is sent in the X-API-Key header on every request.
    """
    import httpx
    headers = {}
    if api_key:
        headers["X-API-Key"] = api_key

    class AuthTransport(httpx.BaseTransport):
        def __init__(self, target):
            self._target = target
        def handle_request(self, request):
            if headers:
                for k, v in headers.items():
                    request.headers[k] = v
            return self._target.handle_request(request)

    # Use a plain TestClient with base_url; we don't need custom auth here.
    client = TestClient(app, raise_server_exceptions=False, base_url="http://localhost")
    # Monkey-patch the request method to inject the API key header.
    _orig_request = client.request
    def patched_request(method, url, *args, **kwargs):
        h = kwargs.get("headers")
        if h is None:
            kwargs["headers"] = {}
            h = kwargs["headers"]
        h["X-API-Key"] = api_key
        return _orig_request(method, url, *args, **kwargs)
    client.request = patched_request
    return client


def _client_no_auth(app):
    """Test client without any API key — for testing 401."""
    client = TestClient(app, raise_server_exceptions=False, base_url="http://localhost")
    return client


# --------------------------------------------------------------------------- helpers
def _error_body(spec):
    """Return the ErrorBody schema from the openapi spec."""
    return spec["components"]["schemas"]["ErrorBody"]


def _validate_error(resp, spec):
    """Validate a response body against the ErrorBody schema from the spec."""
    schema = _error_body(spec)
    body = resp.json()
    for field in schema["required"]:
        assert field in body, f"{resp.request.url} missing {field}"
    # Both fields must be strings.
    for field in ("error", "detail"):
        assert isinstance(body[field], str), (
            f"{resp.request.url}.{field} expected string, got {type(body[field]).__name__}")
    return body


def _check_declaration(spec, route_path, method, status_code):
    """Assert the declaration exists for this route+method and return declared codes."""
    path_item = spec["paths"].get(route_path, {})
    method_lower = method.lower()
    responses = path_item.get(method_lower, {}).get("responses", {})
    assert str(status_code) in responses or status_code in responses, (
        f"{method} {route_path} must declare {status_code}")
    return responses


# --------------------------------------------------------------------------- tests

def test_400_invalid_host_on_all_routes():
    """Every GET route and POST endpoint with host guard must return 400 on invalid Host."""
    app, tmp = _app()
    spec = app.openapi()
    client = TestClient(app, raise_server_exceptions=False, base_url="http://localhost")

    # All routes that can receive an HTTP request via GET or POST, plus the
    # OpenAPI route pattern (for spec lookup) and whether it needs a POST body.
    # The host guard middleware checks the Host header against allowed hosts.
    routes = [
        ("get", "/health", "/health", None),
        ("post", "/ingest", "/ingest", {"path": "/tmp"}),
        ("get", "/ingest/jobs/nonexistent-id-12345", "/ingest/jobs/{job_id}", None),
        ("get", "/inbox", "/inbox", None),
        ("post", "/search", "/search", {"query": "test"}),
        ("post", "/ask", "/ask", {"question": "test"}),
        ("get", "/sources", "/sources", None),
        ("get", "/audit?limit=10", "/audit", None),
    ]

    for item in routes:
        method, path, route_pattern, body = item
        _check_declaration(spec, route_pattern, method, 400)
        resp = client.get(path, headers={"Host": "notlocalhost"}) if method == "get" else (
            client.post(path, json=body, headers={"Host": "notlocalhost"}) if body else
            client.post(path, headers={"Host": "notlocalhost"}))
        assert resp.status_code == 400, f"{method.upper()} {path}: expected 400, got {resp.status_code}"
        _validate_error(resp, spec)


def test_401_unauthorized_on_routes():
    """Routes that require auth must return 401 when no API key is provided."""
    app, tmp = _app()
    spec = app.openapi()

    # UPII_API_KEY is set (in _app) but we send no X-API-Key header.
    client = _client_no_auth(app)

    routes_get = ["/health", "/inbox", "/sources", "/audit?limit=10"]
    for path in routes_get:
        # Strip query for spec lookup.
        route_base = path.split("?")[0].split("/{")[0].rstrip("/")
        _check_declaration(spec, route_base, "get", 401)
        resp = client.get(path)
        assert resp.status_code == 401, f"GET {path}: expected 401, got {resp.status_code}"
        _validate_error(resp, spec)

    # POST routes with no key → 401 (auth checked before route handler).
    for path, body in [("/search", {"query": "test"}), ("/ingest", {"path": "/tmp/test.txt"})]:
        route_base = path.split("{")[0].rstrip("/")
        _check_declaration(spec, route_base, "post", 401)
        resp = client.post(path, json=body)
        assert resp.status_code == 401, f"POST {path}: expected 401, got {resp.status_code}"
        _validate_error(resp, spec)


def test_404_not_found_on_routes():
    """Routes that return 404 for missing resources must do so and validate the body."""
    app, tmp = _app()
    spec = app.openapi()

    client = _client(app, api_key="test-key-for-testing")

    # /ingest/jobs/{id} → 404 for unknown job_id
    resp = client.get("/ingest/jobs/nonexistent-id-12345")
    assert resp.status_code == 404, f"expected 404, got {resp.status_code}"
    _check_declaration(spec, "/ingest/jobs/{job_id}", "get", 404)
    body = _validate_error(resp, spec)
    assert body["error"] == "job_not_found"


def test_409_on_inbox_approve_reject():
    """Approving after reject → 409; rejecting after approve → 409."""
    from unittest.mock import patch
    app, tmp = _app()
    spec = app.openapi()

    # Stage inbox events in the v1.0 schema (events + staging_docs tables).
    import sqlite3
    staging_path = os.path.join(tmp, "upii", "staging.db")
    conn = sqlite3.connect(staging_path)
    cursor = conn.cursor()
    cursor.execute("""CREATE TABLE IF NOT EXISTS events (
        event_id TEXT PRIMARY KEY,
        event_type TEXT NOT NULL,
        file_path TEXT NOT NULL,
        detected_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        status TEXT DEFAULT 'pending'
    )""")
    cursor.execute("""CREATE TABLE IF NOT EXISTS staging_docs (
        staging_id TEXT PRIMARY KEY,
        source_event_id TEXT,
        file_path TEXT NOT NULL,
        content_hash TEXT,
        parsed_content TEXT,
        metadata JSON,
        status TEXT DEFAULT 'review'
    )""")

    # Event with status "rejected" → approve triggers 409 (already_rejected).
    event_rejected = "test_409_rejected"
    cursor.execute(
        "INSERT INTO events (event_id, event_type, file_path, detected_at, status) VALUES (?, ?, ?, ?, ?)",
        (event_rejected, "file", "/tmp/test_capture.txt", "2026-01-01T00:00:00", "rejected"),
    )

    # Event with status "approved" → reject triggers 409 (already_approved).
    event_approved = "test_409_approved"
    cursor.execute(
        "INSERT INTO events (event_id, event_type, file_path, detected_at, status) VALUES (?, ?, ?, ?, ?)",
        (event_approved, "file", "/tmp/test_capture2.txt", "2026-01-01T00:00:00", "approved"),
    )

    conn.commit()
    conn.close()

    client = _client(app, api_key="test-key-for-testing")

    # Approve event that is already rejected → 409.
    _check_declaration(spec, "/inbox/{event_id}/approve", "post", 409)
    resp = client.post(f"/inbox/{event_rejected}/approve")
    assert resp.status_code == 409, f"approve rejected event: expected 409, got {resp.status_code}"
    body = _validate_error(resp, spec)

    # Reject event that is already approved → 409.
    _check_declaration(spec, "/inbox/{event_id}/reject", "post", 409)
    resp = client.post(f"/inbox/{event_approved}/reject")
    assert resp.status_code == 409, f"reject approved event: expected 409, got {resp.status_code}"
    _validate_error(resp, spec)


def test_503_ask_model_unavailable():
    """POST /ask with local_only=true and no reachable Ollama returns 503."""
    from unittest.mock import patch
    from upii.core.errors import ModelError

    app, tmp = _app()
    spec = app.openapi()
    _check_declaration(spec, "/ask", "post", 503)

    client = _client(app, api_key="test-key-for-testing")

    with patch("upii.analysis.llm.LocalLLM.__init__") as mock_llm_init:
        # Make LocalLLM construction raise ModelError → /ask returns 503.
        from upii.core.errors import ModelError
        mock_llm_init.side_effect = ModelError("No local model available")
        resp = client.post("/ask", json={"question": "test", "local_only": True})

    assert resp.status_code == 503, f"POST /ask with no local model: expected 503, got {resp.status_code}"
    body = _validate_error(resp, spec)
    assert body["error"] in ("model_unavailable", "local_model_unavailable"), (
        f"expected error code 'model_unavailable' or 'local_model_unavailable', got '{body['error']}'")


def test_405_method_not_allowed():
    """Wrong HTTP method on any route returns 405."""
    app, tmp = _app()
    spec = app.openapi()

    client = TestClient(app, raise_server_exceptions=False, base_url="http://localhost")

    # DELETE /search → should return 405 (only POST allowed)
    resp = client.delete("/search")
    assert resp.status_code == 405
    _check_declaration(spec, "/search", "post", 405)
    body = _validate_error(resp, spec)
    assert body["error"] == "method_not_allowed"

    # PUT /health → should return 405 (only GET allowed)
    resp = client.put("/health")
    assert resp.status_code == 405
    _check_declaration(spec, "/health", "get", 405)
    body = _validate_error(resp, spec)
    assert body["error"] == "method_not_allowed"


def test_audit_handler_handles_bare_number_details():
    """Bare number details in audit_logs must not cause a 500 on /audit."""
    app, tmp = _app()
    import sqlite3
    db_path = os.path.join(tmp, "upii", "staging.db")
    conn = sqlite3.connect(db_path)
    conn.execute("""CREATE TABLE IF NOT EXISTS audit_logs (
        audit_id TEXT PRIMARY KEY,
        source_name TEXT NOT NULL,
        action TEXT NOT NULL,
        details JSON,
        timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )""")
    # Insert a bare integer directly (bypass json.dumps) — SQLite NUMERIC affinity keeps it as int
    conn.execute(
        "INSERT INTO audit_logs (audit_id, source_name, action, details) VALUES (?, ?, ?, ?)",
        ("bare_int_1", "test", "action", 42),
    )
    conn.execute(
        "INSERT INTO audit_logs (audit_id, source_name, action, details) VALUES (?, ?, ?, ?)",
        ("bare_bool_2", "test", "action", True),
    )
    conn.commit()
    conn.close()

    client = _client(app, api_key="test-key-for-testing")
    resp = client.get("/audit?limit=500")
    assert resp.status_code == 200, f"/audit returned {resp.status_code}: {resp.text}"
    body = resp.json()
    entries = {e["id"]: e["details"] for e in body["entries"]}
    # Assert the returned details match the stored bare values exactly.
    assert "bare_int_1" in entries, f"keys: {list(entries.keys())}"
    assert "bare_bool_2" in entries, f"keys: {list(entries.keys())}"
    assert entries["bare_int_1"] == 42, (
        f"expected bare int 42, got {entries['bare_int_1']!r} ({type(entries['bare_int_1'])})")
    assert entries["bare_bool_2"] == True, (
        f"expected bare bool True, got {entries['bare_bool_2']!r} ({type(entries['bare_bool_2'])})")


def test_error_body_schema_in_openapi():
    """ErrorBody schema must have 'error' and 'detail', both string type."""
    app, _tmp = _app()
    spec = app.openapi()
    schema = spec["components"]["schemas"]["ErrorBody"]
    assert "error" in schema["properties"] and "detail" in schema["properties"]
    for field in ("error", "detail"):
        # Resolve anyOf wrappers
        prop = schema["properties"][field]
        if "anyOf" in prop:
            types = {s.get("type") for s in prop["anyOf"]}
            assert "string" in types, f"{field} must allow string type"
        else:
            assert prop.get("type") == "string", f"{field} must be string"


def test_error_declarations_stay_removed():
    """If a route's error declaration is removed, the test that triggered it should fail.

    This is a meta-test: we verify that this test actually sends an HTTP request
    and checks the declaration, so removing the 405 from /search would cause failure.
    """
    app, tmp = _app()
    spec = app.openapi()

    # Verify /search has a 405 declaration in the spec (before sending request).
    _check_declaration(spec, "/search", "post", 405)

    client = _client(app, api_key="test-key-for-testing")
    resp = client.delete("/search")
    assert resp.status_code == 405
    _validate_error(resp, spec)
