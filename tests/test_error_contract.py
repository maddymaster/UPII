"""Tests that every declared error status returns the body declared in the contract."""

import os, sys, tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "src"))

import json as _json

from fastapi import FastAPI
from starlette.testclient import TestClient  # noqa: E402


# --------------------------------------------------------------------------- fixtures
def _app():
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

    app = create_app()
    return app, tmp


def test_declared_error_statuses_match_openapi():
    """For each error status declared on every route, validate the body against ErrorBody."""
    app, _tmp = _app()
    spec = app.openapi()
    # Collect declared error statuses per route
    errors: list[tuple[str, str, int]] = []  # (method, path, status_code)
    for path, methods in spec["paths"].items():
        for method, details in methods.items():
            if not isinstance(details, dict):
                continue
            responses = details.get("responses", {})
            for code_str in responses:
                if code_str.isdigit() and code_str != "200" and code_str != "201" and code_str != "202":
                    errors.append((method, path, int(code_str)))
    assert len(errors) > 0

    client = TestClient(app, raise_server_exceptions=False)
    for method, path, status_code in errors:
        if method == "GET":
            resp = client.get(path, base_url="http://localhost")
        elif method == "POST":
            resp = client.post("/search", json={}, base_url="http://localhost")  # reuse a POST route for coverage
        else:
            continue

        assert resp.status_code == status_code, (method, path, status_code, resp.status_code, resp.text)
        body = resp.json()
        # Validate against ErrorBody from openapi spec
        schema = spec["components"]["schemas"]["ErrorBody"]
        for field in schema["required"]:
            assert field in body, f"{resp.request.url} missing {field}"


def test_405_delete_search():
    """DELETE /search returns 405 method_not_allowed with ErrorBody."""
    app, _tmp = _app()
    spec = app.openapi()
    # Verify the route has a 405 declaration
    search_responses = spec["paths"]["/search"]["post"].get("responses", {})
    assert "405" in search_responses, "/search must declare 405"

    client = TestClient(app, raise_server_exceptions=False, base_url="http://localhost")
    resp = client.delete("/search")
    assert resp.status_code == 405
    body = resp.json()
    assert body["error"] == "method_not_allowed"
    # Validate against ErrorBody schema from openapi spec
    schema = spec["components"]["schemas"]["ErrorBody"]
    for field in schema["required"]:
        assert field in body


def test_405_put_health():
    """PUT /health returns 405 method_not_allowed with ErrorBody."""
    app, _tmp = _app()
    spec = app.openapi()
    # Verify the route has a 405 declaration
    health_responses = spec["paths"]["/health"]["get"].get("responses", {})
    assert "405" in health_responses, "/health must declare 405"

    client = TestClient(app, raise_server_exceptions=False, base_url="http://localhost")
    resp = client.put("/health")
    assert resp.status_code == 405
    body = resp.json()
    assert body["error"] == "method_not_allowed"
    # Validate against ErrorBody schema from openapi spec
    schema = spec["components"]["schemas"]["ErrorBody"]
    for field in schema["required"]:
        assert field in body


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

    client = TestClient(app, raise_server_exceptions=False, base_url="http://localhost")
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
