"""bench/token_savings.py: prompt building, counting, the not-found row, report and isolation."""
import importlib.util
import json
import os
import sys
from dataclasses import fields

from upii.analysis.llm import NOT_FOUND_TOKEN
from upii.core.config import Config, config
from upii.core.types import RankedChunk

PATH = os.path.join(os.path.dirname(__file__), "..", "bench", "token_savings.py")


def load():
    spec = importlib.util.spec_from_file_location("token_savings", PATH)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["token_savings"] = mod  # dataclasses look the module up while defining Doc
    spec.loader.exec_module(mod)
    return mod


def _docs(ts):
    return [ts.Doc("a.md", "d-a", "Alpha budget is $20k for offsites."),
            ts.Doc("b.md", "d-b", "Beta hiring is paused until Q2. " * 10),
            ts.Doc("c.md", "d-c", "Gamma office moves in December. " * 20)]


def _passage(doc_hash, text):
    return RankedChunk(doc_hash=doc_hash, chunk_hash="c-" + doc_hash, text=text, start_char=0, end_char=len(text))


def test_prompt_is_upiis_answer_prompt():
    ts = load()
    p = ts.answer_prompt("How much for offsites?", [_passage("d-a", "Alpha budget is $20k.")])
    assert "Source [1] (ID: d-a):\nAlpha budget is $20k." in p
    assert "User/My Query: How much for offsites?" in p
    assert NOT_FOUND_TOKEN in p and p.rstrip().endswith("Answer:")


def test_estimate_matches_upii_estimate():
    ts = load()
    assert ts.estimate_tokens("x" * 400) == 100


def test_doc_rag_keeps_distinct_documents_in_rank_order():
    ts = load()
    docs = {d.doc_id: d for d in _docs(ts)}
    results = [_passage("d-c", "g1"), _passage("d-a", "a1"), _passage("d-c", "g2"), _passage("d-x", "?")]
    assert [d.rel_path for d in ts.doc_rag_docs(results, docs)] == ["c.md", "a.md"]


def test_ratio():
    ts = load()
    assert ts.ratio(10, 100) == 0.9
    assert ts.ratio(0, 0) is None


def test_measure_rows_and_not_found():
    ts = load()
    docs = _docs(ts)
    hits = {"offsites?": [_passage("d-a", "Alpha budget is $20k for offsites.")], "unknown?": []}
    questions = [("offsites?", "a.md"), ("unknown?", None)]
    res = ts.measure(docs, "/corpus", len, lambda q: hits[q], questions)
    found, missing = res["rows"]
    # whole corpus holds every document, so it is the largest prompt
    assert found["tokens"]["whole_corpus"] > found["tokens"]["doc_rag"] >= found["tokens"]["upii"] > 0
    assert found["expected_in_context"] is True and found["upii_sources"] == ["a.md"]
    # not found: no model call, nothing sent
    assert missing["found"] is False
    assert missing["tokens"]["upii"] == 0 and missing["tokens"]["doc_rag"] == 0
    assert missing["expected_in_context"] is None and missing["reduction_vs_doc_rag"] is None
    s = res["summary"]
    assert s["answered"] == 1 and s["expected_source_in_context"] == 1 and s["expected_source_questions"] == 1
    assert res["corpus"]["files"] == 3


def test_report_prints_corpus_size_next_to_every_ratio():
    ts = load()
    docs = _docs(ts)
    res = ts.measure(docs, "/corpus", len, lambda q: [_passage("d-a", "x")], [("q?", "a.md")])
    text = ts.report(res, {"commit": "abc", "machine": "m", "when": "t", "counter": "len"})
    size = f"corpus 3 files, {res['corpus']['characters']} characters"
    ratio_lines = [l for l in text.splitlines() if l.startswith("- UPII vs")]
    assert len(ratio_lines) == 2 and all(size in l for l in ratio_lines)
    assert "| 1 | q? |" in text


def test_main_is_isolated_and_writes_report(tmp_path, monkeypatch):
    ts = load()
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    (corpus / "travel.md").write_text("# Travel\nMeals: up to $60 per day while travelling.\n")
    (corpus / "office.md").write_text("# Office\nWe move to the fourth floor on 8 December.\n")
    memory = tmp_path / "memory"
    memory.mkdir()
    monkeypatch.chdir(memory)
    before = {f.name: getattr(config, f.name) for f in fields(Config)}
    out = tmp_path / "out"
    assert ts.main(["--corpus", str(corpus), "--out", str(out)]) == 0
    # the caller's folder and settings are untouched
    assert os.getcwd() == str(memory) and os.listdir(memory) == []
    assert {f.name: getattr(config, f.name) for f in fields(Config)} == before
    data = json.loads((out / "token_savings.json").read_text())
    assert data["corpus"]["files"] == 2
    assert (out / "token_savings_REPORT.md").read_text().startswith("# Token-savings bench")
