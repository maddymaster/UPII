"""T-062: re-ask once when a found answer cites nothing.

The model is stubbed: ``_generate_with_usage`` returns set replies in order and records
each prompt, so the tests count model calls and read the prompts without Ollama.
"""
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from upii.analysis import llm as llm_mod
from upii.analysis.llm import NOT_FOUND_MESSAGE, LocalLLM, Usage
from upii.cli import UNCITED_LABEL, app
from upii.core.config import config as _config
from upii.core.errors import ModelUnavailableError
from upii.core.types import RankedChunk

UNCITED = "$20k is budgeted for team offsites."
CITED = "$20k is budgeted for team offsites [1]."


def _usage(n_in, n_out, ms, estimated=False):
    return Usage(input_tokens=n_in, output_tokens=n_out, latency_ms=ms, model="stub", estimated=estimated)


def _chunks(n=3):
    texts = ["We are allocating $20k for team offsites.", "Operating costs remained flat.",
             "Hiring is paused until Q2."]
    return [RankedChunk(doc_hash=f"doc-{i}", chunk_hash=f"c{i}", text=t, start_char=0, end_char=len(t))
            for i, t in enumerate(texts[:n], 1)]


def _llm(monkeypatch, *replies):
    """A real LocalLLM (local, not mock) whose model calls return ``replies`` in order."""
    monkeypatch.setattr(_config, "llm_provider", "local")
    monkeypatch.setattr("upii.analysis.llm.ollama.list", lambda: {"models": []})
    llm = LocalLLM()
    llm.is_mock = False
    llm.prompts = []
    queue = list(replies)

    def fake(prompt):
        llm.prompts.append(prompt)
        text, usage = queue.pop(0)
        return text, usage

    llm._generate_with_usage = fake
    return llm


def test_uncited_then_cited_keeps_second_answer(monkeypatch):
    llm = _llm(monkeypatch, (UNCITED, _usage(100, 10, 1000)), (CITED, _usage(120, 12, 1500, estimated=True)))
    a = llm.answer("How much for offsites?", _chunks())
    assert len(llm.prompts) == 2
    assert a.found and a.cited == [1] and a.text == CITED
    # usage is the total of both calls; reask is the second call alone
    assert (a.usage.input_tokens, a.usage.output_tokens, a.usage.latency_ms) == (220, 22, 2500)
    assert a.usage.estimated is True
    assert a.reask == _usage(120, 12, 1500, estimated=True)


def test_uncited_twice_falls_back_to_first_answer(monkeypatch):
    llm = _llm(monkeypatch, (UNCITED, _usage(100, 10, 1000)), ("Still no citation.", _usage(120, 12, 1500)))
    a = llm.answer("q", _chunks())
    assert len(llm.prompts) == 2
    assert a.found and a.cited == [] and a.text == UNCITED
    assert a.usage.latency_ms == 2500 and a.reask is not None


def test_cited_first_answer_makes_no_second_call(monkeypatch):
    llm = _llm(monkeypatch, (CITED, _usage(100, 10, 1000)))
    a = llm.answer("q", _chunks())
    assert len(llm.prompts) == 1
    assert a.cited == [1] and a.reask is None and a.usage.latency_ms == 1000


@pytest.mark.parametrize("reply", ["NOT_FOUND", "NOT FOUND"])
def test_not_found_makes_no_second_call(monkeypatch, reply):
    llm = _llm(monkeypatch, (reply, _usage(100, 2, 800)))
    a = llm.answer("q", _chunks())
    assert len(llm.prompts) == 1
    assert not a.found and a.text == NOT_FOUND_MESSAGE and a.reask is None


def test_second_answer_with_out_of_range_citation_is_rejected(monkeypatch):
    llm = _llm(monkeypatch, (UNCITED, _usage(100, 10, 1000)), ("$20k [1], see also [9].", _usage(120, 12, 1500)))
    a = llm.answer("q", _chunks(3))
    assert a.found and a.cited == [] and a.text == UNCITED


@pytest.mark.parametrize("second,shown", [
    ("Second [1] [1000]", "Second [1]"),
    ("Second [1] [2026]", "Second [1]"),
    ("Second [1] [0002]", "Second [1]"),
    ("Second [1] [ 2 ]", "Second [1]"),
    ("Second [1] [0000]", "Second [1]"),
    ("Second [1] [2, 1000]", "Second [1]"),
    ("Second [1] [000000001000]", "Second [1]"),
    ("Second [1] [2]", UNCITED),
    ("Second [1, 1]", UNCITED),
    ("Second [0001]", UNCITED),
    ("NOT FOUND [1, 1000]", NOT_FOUND_MESSAGE),
])
def test_which_answer_is_shown_after_a_second_request(monkeypatch, second, shown):
    # Only plain numbers of up to three digits decide, as they did before lists were read.
    llm = _llm(monkeypatch, (UNCITED, _usage(100, 10, 1000)), (second, _usage(120, 12, 1500)))
    a = llm.answer("q", _chunks(1))
    assert a.text == shown
    assert a.cited == ([1] if shown == "Second [1]" else [])
    assert a.found is (shown != NOT_FOUND_MESSAGE)


def test_second_answer_not_found_is_not_found(monkeypatch):
    # T-063 (human decision 2026-12-11): the re-ask's NOT_FOUND token is an abstention.
    # Under T-062 this fell back to the first answer (found, uncited).
    llm = _llm(monkeypatch, (UNCITED, _usage(100, 10, 1000)), ("NOT_FOUND", _usage(120, 2, 900)))
    a = llm.answer("q", _chunks())
    assert not a.found and a.cited == [] and a.text == NOT_FOUND_MESSAGE
    assert a.usage.latency_ms == 1900 and a.reask == _usage(120, 2, 900)


# -- T-063: a refusal in words, confirmed with the token on the re-ask, is not found ------
REFUSAL = "I couldn't find any information about our parental leave policy in the provided context."


def test_refusal_then_token_is_not_found(monkeypatch):
    llm = _llm(monkeypatch, (REFUSAL, _usage(100, 20, 1000)), ("NOT_FOUND", _usage(120, 2, 900)))
    a = llm.answer("What is our parental leave policy?", _chunks())
    assert len(llm.prompts) == 2
    assert (a.found, a.cited, a.text) == (False, [], NOT_FOUND_MESSAGE)
    assert (a.usage.input_tokens, a.usage.output_tokens, a.usage.latency_ms) == (220, 22, 1900)
    assert a.reask is not None


@pytest.mark.parametrize("second", ["NOT FOUND", "NOT-FOUND", "NOTFOUND", "Sorry. NOT_FOUND", "NOT_FOUND [1]"])
def test_reask_token_and_uncited_variants_are_not_found(monkeypatch, second):
    llm = _llm(monkeypatch, (REFUSAL, _usage(100, 20, 1000)), (second, _usage(120, 2, 900)))
    a = llm.answer("q", _chunks())
    assert (a.found, a.cited, a.text) == (False, [], NOT_FOUND_MESSAGE)


def test_reask_cited_variant_is_an_answer(monkeypatch):
    # Same rule as the first call: a cited "NOT FOUND" quotes a document, it does not decline.
    llm = _llm(monkeypatch, (UNCITED, _usage(100, 10, 1000)), ("The page returned 404 NOT FOUND [1].", _usage(120, 12, 900)))
    a = llm.answer("q", _chunks())
    assert a.found and a.cited == [1]


def test_refusal_twice_in_words_stays_found_uncited(monkeypatch):
    llm = _llm(monkeypatch, (REFUSAL, _usage(100, 20, 1000)), ("There is no mention of that in my files.", _usage(120, 12, 900)))
    a = llm.answer("q", _chunks())
    assert (a.found, a.cited, a.text) == (True, [], REFUSAL)  # T-061 label path, as before


def test_reask_provider_error_is_not_an_abstention(monkeypatch):
    llm = _llm(monkeypatch, (REFUSAL, _usage(100, 20, 1000)), ("Connection Failed: NOT FOUND", _usage(120, 5, 50, True)))
    a = llm.answer("q", _chunks())
    assert (a.found, a.cited, a.text) == (True, [], REFUSAL)


@pytest.mark.parametrize("which", ["first", "reask"])
def test_prompts_carry_the_stricter_not_found_line(monkeypatch, which):
    llm = _llm(monkeypatch, (UNCITED, _usage(100, 10, 1000)), (CITED, _usage(120, 12, 1500)))
    llm.answer("q", _chunks())
    prompt = llm.prompts[0 if which == "first" else 1]
    assert "your whole reply must be exactly NOT_FOUND: no explanation, no apology" in prompt


def test_model_lost_at_the_reask_is_an_error(monkeypatch):
    monkeypatch.setattr(_config, "llm_provider", "local")
    monkeypatch.setattr("upii.analysis.llm.ollama.list", lambda: {"models": []})
    replies = [{"response": UNCITED, "prompt_eval_count": 100, "eval_count": 10}]

    def generate(**_):
        if not replies:
            raise RuntimeError("model unloaded")
        return replies.pop()

    monkeypatch.setattr("upii.analysis.llm.ollama.generate", generate)
    llm = LocalLLM()
    with pytest.raises(ModelUnavailableError):
        llm.answer("q", _chunks())
    assert replies == []  # the first call did answer


@pytest.mark.parametrize("reply", ["Gemini API Error: 403 API key expired", "Connection Failed: timed out",
                                   "Error: Empty or malformed response from Gemini."])
def test_provider_error_is_not_reasked(monkeypatch, reply):
    llm = _llm(monkeypatch, (reply, _usage(100, 10, 50, True)))
    a = llm.answer("q", _chunks())
    assert len(llm.prompts) == 1 and a.reask is None


def test_switch_off_makes_no_second_call(monkeypatch):
    monkeypatch.setattr(llm_mod, "REASK_UNCITED", False)
    llm = _llm(monkeypatch, (UNCITED, _usage(100, 10, 1000)))
    a = llm.answer("q", _chunks())
    assert len(llm.prompts) == 1 and a.cited == [] and a.reask is None


def test_reask_prompt_is_stricter_with_same_sources(monkeypatch):
    llm = _llm(monkeypatch, (UNCITED, _usage(100, 10, 1000)), (CITED, _usage(120, 12, 1500)))
    llm.answer("How much for offsites?", _chunks())
    first, second = llm.prompts
    assert "previous answer cited no source" not in first
    assert "previous answer cited no source" in second
    assert "Use only the source numbers listed above" in second
    for n in (1, 2, 3):
        assert f"Source [{n}]" in second
    assert "How much for offsites?" in second
    assert second.rstrip().endswith("Answer:") and second.count("Answer:") == 1


def test_cli_shows_closest_passage_when_reask_also_uncited(monkeypatch):
    llm = _llm(monkeypatch, (UNCITED, _usage(100, 10, 1000)), ("Still no citation.", _usage(120, 12, 1500)))
    llm.model_label = lambda: "stub (ollama, local)"
    with patch("upii.analysis.search.SearchEngine") as engine, \
            patch("upii.analysis.llm.LocalLLM", return_value=llm):
        engine.return_value.search.return_value = _chunks()
        r = CliRunner().invoke(app, ["ask", "How much is budgeted for team offsites?"])
    assert r.exit_code == 0, r.output
    out = " ".join(r.stdout.split())
    assert len(llm.prompts) == 2
    assert UNCITED_LABEL + ":" in out and "doc-1" in out
    assert "Sources used" not in out
    assert "Tokens: 220 in, 22 out · 2.5 s" in out


def test_cli_lists_cited_source_after_successful_reask(monkeypatch):
    llm = _llm(monkeypatch, (UNCITED, _usage(100, 10, 1000)), (CITED, _usage(120, 12, 1500)))
    llm.model_label = lambda: "stub (ollama, local)"
    with patch("upii.analysis.search.SearchEngine") as engine, \
            patch("upii.analysis.llm.LocalLLM", return_value=llm):
        engine.return_value.search.return_value = _chunks()
        r = CliRunner().invoke(app, ["ask", "How much is budgeted for team offsites?"])
    assert r.exit_code == 0, r.output
    out = " ".join(r.stdout.split())
    assert "Sources used" in out and "[1] doc-1" in out
    assert UNCITED_LABEL not in out
