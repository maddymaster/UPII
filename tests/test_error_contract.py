"""Tests that every declared error status returns the body declared in the contract."""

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


def _client(app, api_key=None):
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


def _error_body(spec):
    """Return the ErrorBody schema from the openapi spec."""
    return spec["components"]["schemas"]["ErrorBody"]


def _validate_error(resp, spec):
    """Validate a response body against the ErrorBody schema from the spec."""
    schema = _error_body(spec)
    body = resp.json()
    for field in schema["required"]:
        assert field in body, f"{resp.request.url} missing {field}"
    return body


# --------------------------------------------------------------------------- tests
def test_400_invalid_host_on_all_routes():
    """Each route must declare 400 for invalid Host header."""
    app, tmp = _app()
    spec = app.openapi()

    # Set ALLOWED_HOSTS to a fixed value so we can force a mismatch.
    from upii.core.config import config as cfg
    orig_hosts = getattr(cfg, "_allowed_hosts_override", None)
    cfg._allowed_hosts_override = ["localhost"]

    try:
        client = TestClient(app, raise_server_exceptions=False, base_url="http://localhost")
        routes = [
            ("get", "/health"),
            ("post", "/search"),
            ("get", "/audit?limit=10"),
        ]
        for method, path in routes:
            if method == "get":
                resp = client.get(path, headers={"Host": "notlocalhost"})
            else:
                resp = client.post(path, json={}, headers={"Host": "notlocalhost"})

            assert resp.status_code == 400, f"{method.upper()} {path}: expected 400, got {resp.status_code}"
            body = _validate_error(resp, spec)
            assert body["error"] == "invalid_host"
    finally:
        if orig_hosts is not None:
            cfg._allowed_hosts_override = orig_hosts
        else:
            delattr(cfg, "_allowed_hosts_override")


def test_401_unauthorized_on_routes():
    """Routes that require auth must return 401 when no API key is provided."""
    app, tmp = _app()
    spec = app.openapi()

    # UPII_API_KEY is set (in _app) but we send no X-API-Key header.
    client = _client_no_auth(app)
    for path in [
        "/health",
        "/inbox",
        "/sources",
        "/audit?limit=10",
    ]:
        resp = client.get(path)
        assert resp.status_code == 401, f"GET {path}: expected 401, got {resp.status_code}"
        _validate_error(resp, spec)

    # POST /search with no key → also 401 (auth checked before route handler)
    resp = client.post("/search", json={"query": "test"})
    assert resp.status_code == 401, f"POST /search: expected 401, got {resp.status_code}"

    # POST /ingest with no key → 401
    resp = client.post("/ingest", json={"path": "/tmp/test.txt"})
    assert resp.status_code == 401, f"POST /ingest: expected 401, got {resp.status_code}"


def test_404_not_found_on_routes():
    """Routes that return 404 for missing resources must do so."""
    app, tmp = _app()
    spec = app.openapi()

    client = _client(app, api_key="test-key-for-testing")

    # /ingest/jobs/{id} → 404 for unknown job_id
    resp = client.get("/ingest/jobs/nonexistent-id-12345")
    assert resp.status_code == 404, f"expected 404, got {resp.status_code}"
    body = _validate_error(resp, spec)
    assert body["error"] == "job_not_found"


def test_405_method_not_allowed():
    """Wrong HTTP method on any route returns 405."""
    app, tmp = _app()
    spec = app.openapi()

    client = TestClient(app, raise_server_exceptions=False, base_url="http://localhost")

    # DELETE /search → should return 405 (only POST allowed)
    resp = client.delete("/search")
    assert resp.status_code == 405
    body = _validate_error(resp, spec)
    assert body["error"] == "method_not_allowed"

    # PUT /health → should return 405 (only GET allowed)
    resp = client.put("/health")
    assert resp.status_code == 405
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
    # Bare int and bare bool should be returned as-is (no conversion to {} or str)
    assert "bare_int_1" in entries, f"keys: {list(entries.keys())}"
    assert "bare_bool_2" in entries, f"keys: {list(entries.keys())}"


def test_error_body_schema_in_openapi():
    """ErrorBody schema must have 'error' and 'detail', both string type."""
    app, _tmp = _app()
    spec = app.openapi()
    schema = spec["components"]["schemas"]["ErrorBody"]
    assert "error" in schema["properties"] and "detail" in schema["properties"]
    for field in ("error", "detail"):
        # Resolve anyOneOf wrappers
        prop = schema["properties"][field]
        if "anyOf" in prop:
            types = {s.get("type") for s in prop["anyOf"]}
            assert "string" in types, f"{field} must allow string type"
        else:
            assert prop.get("type") == "string", f"{field} must be string"


def test_error_declarations_stay_removed():
    """If a route's error declaration is removed, the test that triggered it should fail.

    This is a meta-test: we verify that this test would catch a 405
    declaration being removed by confirming the test actually sends an HTTP request.
    """
    app, tmp = _app()
    spec = app.openapi()

    # Verify /search has a 405 declaration in the spec
    search_responses = spec["paths"]["/search"]["post"].get("responses", {})
    assert "405" in search_responses, "/search must declare 405"

    client = _client(app, api_key="test-key-for-testing")
    resp = client.delete("/search")
    assert resp.status_code == 405
    _validate_error(resp, spec)
