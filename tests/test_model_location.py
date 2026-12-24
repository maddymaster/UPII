"""T-101: /ask shows the Ollama host in model.location only to loopback callers.

The caller is the TCP peer address (request.client.host), never the Host header, which
the client controls. Non-loopback or unknown callers get "remote". Tested through /ask,
not through LocalLLM.model_info(), which keeps the full value for the CLI, MCP and the
overlay.
"""
from unittest.mock import patch

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from upii.api.server import create_app  # noqa: E402
from upii.core.config import config  # noqa: E402

from test_http_api import BASE_URL, _notes, workspace  # noqa: E402,F401

HOST = "ollama.internal"
REMOTE = f"remote(http://{HOST}:11434)"


def _ask(root, caller, ollama_host=f"http://{HOST}:11434", monkeypatch=None):
    if ollama_host:
        monkeypatch.setenv("OLLAMA_HOST", ollama_host)
    else:
        monkeypatch.delenv("OLLAMA_HOST", raising=False)
    kw = {"client": caller} if caller is not None else {}
    client = TestClient(create_app(), base_url=BASE_URL, **kw)
    assert client.post("/ingest", json={"path": str(_notes(root))}).status_code == 200
    with patch("upii.analysis.llm.ollama.list", return_value={"models": []}), \
         patch("upii.analysis.llm.ollama.generate", return_value={"response": "an answer [1]"}):
        resp = client.post("/ask", json={"question": "Alpha?"})
    assert resp.status_code == 200, resp.text
    return resp


@pytest.mark.parametrize("caller", [("127.0.0.1", 50000), ("::1", 50000), ("127.0.0.9", 50000)])
def test_loopback_caller_sees_the_host(workspace, monkeypatch, caller):  # noqa: F811
    root, _ = workspace
    body = _ask(root, caller, monkeypatch=monkeypatch).json()
    assert body["model"] == {"name": config.llm_model, "provider": "ollama", "location": REMOTE}


@pytest.mark.parametrize("caller", [("192.168.1.20", 50000), ("10.0.0.5", 50000),
                                    ("testclient", 50000)])
def test_other_callers_see_only_remote(workspace, monkeypatch, caller):  # noqa: F811
    root, _ = workspace
    resp = _ask(root, caller, monkeypatch=monkeypatch)
    assert resp.json()["model"] == {"name": config.llm_model, "provider": "ollama", "location": "remote"}
    assert HOST not in resp.text


def test_the_host_header_does_not_make_a_caller_loopback(workspace, monkeypatch):  # noqa: F811
    root, _ = workspace
    # base_url sends Host: 127.0.0.1; the peer is a LAN address.
    resp = _ask(root, ("192.168.1.20", 50000), monkeypatch=monkeypatch)
    assert resp.json()["model"]["location"] == "remote"


@pytest.mark.parametrize("caller", [("127.0.0.1", 50000), ("192.168.1.20", 50000)])
def test_local_ollama_is_local_for_everyone(workspace, monkeypatch, caller):  # noqa: F811
    root, _ = workspace
    body = _ask(root, caller, ollama_host=None, monkeypatch=monkeypatch).json()
    assert body["model"]["location"] == "local"


def test_model_info_itself_keeps_the_host(monkeypatch):
    # The CLI, MCP server and overlay call model_info() directly and keep the full value.
    from upii.analysis.llm import LocalLLM
    monkeypatch.setenv("OLLAMA_HOST", f"http://{HOST}:11434")
    with patch("upii.analysis.llm.ollama.list", return_value={"models": []}):
        info = LocalLLM(provider="local").model_info()
    assert info["location"] == REMOTE
