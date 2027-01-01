"""No surface shows a stand-in answer when the model does not reply.

Ollama can be down, or up without the model installed. Both must end in a clear "no model"
message on the CLI, the HTTP API, MCP and the overlay. The embedder, index and search are
stubbed; the model client is the real one.
"""
import re
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from typer.testing import CliRunner

import upii
from upii import cli
from upii.analysis.llm import LocalLLM
from upii.core.config import config
from upii.core.errors import ModelUnavailableError
from upii.core.types import RankedChunk

STAND_IN = re.compile(r"simulated|mock", re.I)


def _chunks():
    return [RankedChunk(doc_hash="d", chunk_hash="c", text="We are allocating $20k for team offsites.",
                        start_char=0, end_char=41, similarity=0.9)]


@pytest.fixture(params=["ollama down", "model missing"])
def no_model(request, monkeypatch):
    monkeypatch.setattr(config, "llm_provider", "local")
    monkeypatch.setattr(config, "gemini_api_key", "")

    def refuse(**_):
        raise RuntimeError("model not found")

    def down():
        raise ConnectionError("connection refused")

    monkeypatch.setattr("upii.analysis.llm.ollama.list",
                        down if request.param == "ollama down" else lambda: {"models": []})
    monkeypatch.setattr("upii.analysis.llm.ollama.generate", refuse)
    return request.param


@pytest.fixture
def folder(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config, "db_path", str(tmp_path / "upii.db"))
    monkeypatch.setattr(config, "vector_store_path", str(tmp_path / "vectors"))
    monkeypatch.setattr(config, "staging_db_path", str(tmp_path / "staging.db"))
    (tmp_path / "upii.db").write_bytes(b"")
    monkeypatch.setattr(cli, "_find_running_server", lambda: None)
    return tmp_path


def _invoke(*args):
    with patch("upii.analysis.search.SearchEngine") as engine:
        engine.return_value.search.return_value = _chunks()
        return CliRunner().invoke(cli.app, list(args))


def test_answer_and_generate_raise(no_model):
    with pytest.raises(ModelUnavailableError):
        LocalLLM().answer("How much for offsites?", _chunks())
    with pytest.raises(ModelUnavailableError):
        LocalLLM().generate("Prompt")


def test_cli_ask_says_there_is_no_answer(no_model, folder):
    r = _invoke("ask", "How much for offsites?")
    out = " ".join(r.output.split())
    assert r.exit_code == 1
    assert "No answer:" in out and "ollama" in out and "--no-answer" in out
    assert "Answered by" not in out and "Verification" not in out
    assert not STAND_IN.search(out)


def test_cli_ask_still_shows_passages_without_a_model(no_model, folder):
    r = _invoke("ask", "How much for offsites?", "--no-answer")
    assert r.exit_code == 0 and "$20k" in r.output


def test_cli_write_prints_no_draft(no_model, folder):
    r = _invoke("write", "team offsites")
    out = " ".join(r.output.split())
    assert r.exit_code == 1, out
    assert "No draft:" in out and "Generated Draft" not in out
    assert not STAND_IN.search(out)


def test_cli_reports_a_running_server_without_a_model(folder, monkeypatch):
    monkeypatch.setattr(cli, "_find_running_server", lambda: "http://127.0.0.1:8799")
    monkeypatch.setattr(cli, "_http_json", lambda *a: (503, {
        "error": "local_model_unavailable", "detail": "Local generation failed."}))
    with patch("upii.analysis.search.SearchEngine") as engine:
        r = CliRunner().invoke(cli.app, ["ask", "How much for offsites?"])
        assert not engine.called
    out = " ".join(r.output.split())
    assert r.exit_code == 1 and "No answer:" in out and "ollama list" in out


@pytest.mark.parametrize("local_only", [True, False])
def test_http_ask_is_an_error(no_model, folder, monkeypatch, local_only):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from upii.analysis.search import SearchEngine
    from upii.api.server import create_app

    monkeypatch.delenv("UPII_API_KEY", raising=False)
    (folder / "upii.db").unlink()
    monkeypatch.setattr(SearchEngine, "__init__", lambda self, *a, **k: None)
    monkeypatch.setattr(SearchEngine, "search", lambda self, *a, **k: _chunks())
    client = TestClient(create_app(), base_url="http://127.0.0.1")
    r = client.post("/ask", json={"question": "How much for offsites?", "local_only": local_only})
    assert (r.status_code, r.json()["error"]) == (503, "local_model_unavailable"), r.text
    assert "answer" not in r.json() and not STAND_IN.search(r.text)


def test_overlay_shows_an_error(no_model, monkeypatch):
    for name in ("webview", "pynput", "pynput.keyboard"):  # not on a headless machine
        if name not in sys.modules:
            monkeypatch.setitem(sys.modules, name, MagicMock())
    from upii.overlay import app as overlay
    monkeypatch.setattr(overlay, "ContextRehydrator",
                        lambda: type("R", (), {"rehydrate": lambda self, *a, **k: _chunks()})())
    result = overlay.OverlayAPI().query("How much for offsites?")
    assert set(result) == {"error"} and "ollama" in result["error"].lower()
    assert not STAND_IN.search(result["error"])


def test_the_package_holds_no_stand_in_answer():
    root = Path(upii.__file__).parent
    hits = [str(p.relative_to(root)) for p in root.rglob("*.py")
            if "simulated ai response" in p.read_text(encoding="utf-8").lower()]
    assert hits == []
