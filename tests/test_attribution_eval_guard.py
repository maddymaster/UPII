"""The attributed-synthesis evaluation must never report on a run without its model.

Ollama can be down, or up without the model installed; the second case only shows on the
first call.
"""
import os
import sys

import pytest

# ``eval`` lives at the repo root, not under the installed ``upii`` package.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from eval import run_attributed_synthesis_eval as ev  # noqa: E402
from upii.core.config import config  # noqa: E402


def _ollama(monkeypatch, generate):
    monkeypatch.setattr("upii.analysis.llm.ollama.list", lambda: {"models": []})
    monkeypatch.setattr("upii.analysis.llm.ollama.generate", generate)


def _missing_model(**kwargs):
    raise RuntimeError("model 'absent' not found")


def test_missing_model_is_refused_before_ingest_and_config_is_restored(monkeypatch):
    _ollama(monkeypatch, _missing_model)
    monkeypatch.setattr(ev, "ingest_documents", lambda *a, **k: pytest.fail("ingested without a model"))
    before = (config.db_path, config.vector_store_path, config.llm_model, config.llm_provider,
              config.rag_min_similarity)
    with pytest.raises(RuntimeError, match="refusing to score"):
        ev.run_eval("absent", 0.2, 42, 1)
    assert before == (config.db_path, config.vector_store_path, config.llm_model, config.llm_provider,
                      config.rag_min_similarity)


def test_ollama_down_is_refused(monkeypatch):
    def down():
        raise ConnectionError("connection refused")

    monkeypatch.setattr("upii.analysis.llm.ollama.list", down)
    with pytest.raises(RuntimeError, match="refusing to score"):
        ev.run_eval("any", 0.2, 42, 1)


def test_no_report_is_written_when_the_model_is_missing(monkeypatch, tmp_path):
    _ollama(monkeypatch, _missing_model)
    out_json, out_md = tmp_path / "r.json", tmp_path / "r.md"
    monkeypatch.setattr(sys, "argv", ["eval", "--model", "absent", "--out-json", str(out_json),
                                      "--out-md", str(out_md)])
    with pytest.raises(RuntimeError):
        ev.main()
    assert not out_json.exists() and not out_md.exists()


def test_model_lost_halfway_stops_the_run(monkeypatch):
    """The test prompt works, then every later call fails: no record may be scored."""
    calls = []

    def generate(**kwargs):
        calls.append(kwargs["prompt"])
        if len(calls) > 1:
            raise RuntimeError("model unloaded")
        return {"response": "OK"}

    _ollama(monkeypatch, generate)
    # A question the corpus answers, so retrieval returns passages and the model is called.
    question = next(q for q in ev.load_questions(limit=0) if q["answerable"])
    monkeypatch.setattr(ev, "load_questions", lambda seed, limit: [question])
    with pytest.raises(RuntimeError, match=question["id"]):
        ev.run_eval("lost", 0.0, 42, 1)
    assert len(calls) > 1


def _one_question(monkeypatch):
    question = next(q for q in ev.load_questions(limit=0) if q["answerable"])
    monkeypatch.setattr(ev, "load_questions", lambda seed, limit: [question])
    return question


def _run_main(monkeypatch, tmp_path):
    out_json, out_md = tmp_path / "r.json", tmp_path / "r.md"
    monkeypatch.setattr(sys, "argv", ["eval", "--model", "m", "--min-similarity", "0", "--limit", "1",
                                      "--out-json", str(out_json), "--out-md", str(out_md)])
    try:
        ev.main()
    finally:
        assert not out_json.exists() and not out_md.exists()


def test_model_lost_at_the_last_citation_retry_writes_no_report(monkeypatch, tmp_path):
    """The last question gets an uncited first answer, then the model is gone."""
    replies = [{"response": "OK"}, {"response": "Cloud spend is capped"}]

    def generate(**kwargs):
        if not replies:
            raise RuntimeError("model unloaded")
        return replies.pop(0)

    _ollama(monkeypatch, generate)
    question = _one_question(monkeypatch)
    with pytest.raises(RuntimeError, match=question["id"]):
        _run_main(monkeypatch, tmp_path)
    assert replies == []


@pytest.mark.parametrize("answers_before_switch,when", [(1, "on a test prompt"), (2, "question")])
def test_another_provider_is_refused_without_any_error(monkeypatch, tmp_path, answers_before_switch, when):
    calls = []

    def generate(**kwargs):
        calls.append(1)
        return {"response": "OK [1]"}

    _ollama(monkeypatch, generate)
    _one_question(monkeypatch)
    real = ev.LocalLLM.model_info
    monkeypatch.setattr(ev.LocalLLM, "model_info", lambda self: (
        {"name": "x", "provider": "gemini", "location": "remote"} if len(calls) >= answers_before_switch
        else real(self)))
    with pytest.raises(RuntimeError, match=when):
        _run_main(monkeypatch, tmp_path)
    assert len(calls) == answers_before_switch
