"""Tests for attributed synthesis and answer verification.

Covers:
  - Citation sanitization (stripping out-of-range/hallucinated [n], multi-citations [1, 2])
  - Deterministic sentence-level groundedness and quoted-span verification
  - Configurable retrieval-confidence abstention threshold (env, CLI, HTTP API, MCP)
  - Consistent structured verification output across CLI, HTTP API, and MCP
"""
from __future__ import annotations

import hashlib
import re
from unittest.mock import patch

import numpy as np
import pytest
from typer.testing import CliRunner

from upii.analysis.embeddings import Embedder
from upii.analysis.llm import NOT_FOUND_MESSAGE, LocalLLM, Usage
from upii.analysis.verification import (
    extract_citation_numbers,
    sanitize_citations,
    split_sentences,
    verify_answer,
)
from upii.cli import app, format_verification
from upii.core.config import Config, config
from upii.core.types import Chunk, RankedChunk


def _chunks():
    texts = [
        "CI runners are the bulk of cloud spend at roughly $900/month.",
        "Our monthly cloud spend is capped at $1,500; anything above that needs sign-off.",
        "Document and chunk metadata (paths, hashes, offsets) live in a SQLite database.",
    ]
    return [
        RankedChunk(doc_hash=f"doc-{i}", chunk_hash=f"c{i}", text=t, start_char=0, end_char=len(t))
        for i, t in enumerate(texts, 1)
    ]


def _usage(ms=500):
    return Usage(input_tokens=100, output_tokens=20, latency_ms=ms, model="stub", estimated=False)


def _stub_llm(monkeypatch, *replies):
    monkeypatch.setattr(config, "llm_provider", "local")
    monkeypatch.setattr("upii.analysis.llm.ollama.list", lambda: {"models": []})
    llm = LocalLLM()
    llm.is_mock = False
    queue = list(replies)
    llm.prompts = []

    def fake(prompt):
        llm.prompts.append(prompt)
        return queue.pop(0)

    llm._generate_with_usage = fake
    return llm


# -- 1. Citation sanitization -------------------------------------------------

def test_sanitize_strips_out_of_range_citations():
    cleaned, valid, invalid = sanitize_citations(
        "CI runners cost $900/month [1] and were audited by [99] and [0].", num_chunks=3
    )
    assert valid == [1]
    assert invalid == [0, 99]
    assert "[99]" not in cleaned
    assert "[0]" not in cleaned
    assert "[1]" in cleaned
    assert "  " not in cleaned


def test_sanitize_handles_multi_citation_brackets():
    cleaned, valid, invalid = sanitize_citations(
        "Cloud spend is $900/month under the $1,500 cap [1, 2, 99].", num_chunks=3
    )
    assert valid == [1, 2]
    assert invalid == [99]
    assert "[1][2]" in cleaned
    assert "99" not in cleaned


def test_extract_citation_numbers_single_and_multi():
    assert extract_citation_numbers("A [1] and B [2, 3] and C [1].") == [1, 2, 3, 1]


def test_llm_answer_strips_hallucinated_citation_from_text(monkeypatch):
    llm = _stub_llm(
        monkeypatch,
        ("CI runners cost roughly $900/month [1], per finance [99].", _usage()),
    )
    ans = llm.answer("What is the CI cost?", _chunks())
    assert ans.found is True
    assert ans.cited == [1]
    assert "[99]" not in ans.text
    assert ans.verification is not None
    assert ans.verification.stripped_citations == [99]
    assert ans.verification.citation_validity == pytest.approx(0.5)


def test_llm_answer_only_invalid_citation_triggers_reask_and_strips_on_fallback(monkeypatch):
    llm = _stub_llm(
        monkeypatch,
        ("CI runners cost $900/month [99].", _usage()),
        ("Still uncited.", _usage()),
    )
    ans = llm.answer("What is the CI cost?", _chunks())
    assert len(llm.prompts) == 2
    assert ans.found is True
    assert ans.cited == []
    assert "[99]" not in ans.text
    assert ans.verification is not None
    assert ans.verification.verified is False
    assert ans.verification.stripped_citations == [99]


# -- 2. Sentence-level groundedness & quoted-span verification ----------------

def test_verify_supported_answer():
    chunks = _chunks()
    text = (
        "CI runners account for most cloud spend at roughly $900/month [1]. "
        "Monthly cloud spend is capped at $1,500 and needs sign-off above that [2]."
    )
    v = verify_answer(text, chunks, found=True, cited=[1, 2])
    assert v.verified is True
    assert v.citation_validity == 1.0
    assert v.groundedness_score == 1.0
    assert v.ungrounded_count == 0
    assert v.uncited_count == 0
    assert len(v.sentences) == 2
    assert all(s.supported and s.reason == "supported" for s in v.sentences)


def test_verify_flags_unsupported_hallucinated_claim():
    chunks = _chunks()
    v = verify_answer(
        "The lunar rover battery weighs 42 kilograms [1].",
        chunks,
        found=True,
        cited=[1],
    )
    assert v.verified is False
    assert v.groundedness_score == 0.0
    assert v.ungrounded_count == 1
    assert v.sentences[0].reason == "low_overlap"


def test_verify_flags_uncited_sentence():
    chunks = _chunks()
    text = (
        "CI runners cost roughly $900/month [1]. "
        "We also plan to migrate everything to bare metal next summer."
    )
    v = verify_answer(text, chunks, found=True, cited=[1])
    assert v.uncited_count == 1
    assert v.ungrounded_count == 1
    assert v.groundedness_score == pytest.approx(0.5)
    assert v.sentences[1].reason == "uncited"


def test_verify_checks_quoted_spans():
    chunks = _chunks()
    good = verify_answer(
        'The document states "CI runners are the bulk of cloud spend" [1].',
        chunks,
        found=True,
        cited=[1],
    )
    assert good.verified is True
    assert good.sentences[0].quoted_spans_ok is True

    bad = verify_answer(
        'The document states "cloud spend is completely free forever" [1].',
        chunks,
        found=True,
        cited=[1],
    )
    assert bad.verified is False
    assert bad.sentences[0].quoted_spans_ok is False
    assert bad.sentences[0].reason == "unverified_quote"


def test_verify_abstention_is_clean():
    v = verify_answer(NOT_FOUND_MESSAGE, _chunks(), found=False, cited=[])
    assert v.verified is True
    assert v.citation_validity == 1.0
    assert v.groundedness_score == 1.0
    assert v.cited_count == 0
    assert v.sentences == []


def test_split_sentences_preserves_decimals():
    sents = split_sentences("Version 0.10.1 uses 0.20 threshold [1]. Recall is 0.958 [2].")
    assert len(sents) == 2


# -- 3. Configurable threshold & CLI/HTTP/MCP consistency ---------------------

def test_config_loads_env_min_similarity(monkeypatch, tmp_path):
    monkeypatch.setenv("UPII_RAG_MIN_SIMILARITY", "0.42")
    cfg = Config.load(str(tmp_path / "nonexistent.yaml"))
    assert cfg.rag_min_similarity == pytest.approx(0.42)


class _BagModel:
    DIM = 64
    STOP = {"what", "is", "the", "of", "a", "by", "in", "for"}

    def _vec(self, text):
        v = np.zeros(self.DIM)
        for w in re.findall(r"[a-z]+", text.lower()):
            if w not in self.STOP:
                v[hashlib.sha256(w.encode()).digest()[0] % self.DIM] += 1.0
        n = np.linalg.norm(v)
        return v / n if n else v

    def encode(self, texts, **_):
        if isinstance(texts, str):
            return self._vec(texts)
        return np.array([self._vec(t) for t in texts])


@pytest.fixture
def isolated_store(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(Embedder, "_instance", _BagModel())
    monkeypatch.setattr(config, "db_path", str(tmp_path / "upii.db"))
    monkeypatch.setattr(config, "vector_store_path", str(tmp_path / "vectors"))
    monkeypatch.setattr(config, "staging_db_path", str(tmp_path / "staging.db"))
    monkeypatch.setattr(config, "gemini_api_key", "")
    monkeypatch.setattr(config, "llm_provider", "local")
    monkeypatch.setattr(config, "rag_min_similarity", 0.20)

    notes = tmp_path / "notes"
    notes.mkdir()
    (notes / "cloud.md").write_text(
        "CI runners are the bulk of cloud spend at roughly $900/month.\n",
        encoding="utf-8",
    )

    from upii.ingestion.chunker import RecursiveChunker
    from upii.ingestion.loader import LocalLoader
    from upii.ingestion.pipeline import ingest_documents
    from upii.storage.db import DB
    from upii.storage.vector import LocalVectorStore

    db = DB()
    db.init_db()
    ingest_documents(LocalLoader().load(str(notes)), db, LocalVectorStore(), Embedder(), RecursiveChunker())

    with patch("upii.analysis.llm.ollama.list", return_value={"models": []}),          patch("upii.analysis.llm.ollama.generate",
               return_value={"response": "CI runners are the bulk of cloud spend at $900/month [1].",
                             "prompt_eval_count": 80, "eval_count": 14}) as gen:
        yield gen


def test_cli_min_similarity_and_verification_line(isolated_store):
    runner = CliRunner()
    # Strict threshold -> abstains without calling model
    r_strict = runner.invoke(app, ["ask", "cloud spend", "--min-similarity", "0.99"])
    assert r_strict.exit_code == 0, r_strict.output
    assert "Not found in your memory" in r_strict.stdout
    assert "0.99" in r_strict.stdout
    isolated_store.assert_not_called()

    # Normal threshold -> answers and displays Verification line
    r_ok = runner.invoke(app, ["ask", "cloud spend", "--min-similarity", "0.10"])
    assert r_ok.exit_code == 0, r_ok.output
    assert "Sources matched (1/1 sentences)" in " ".join(r_ok.stdout.split())
    assert "does not prove a claim" in " ".join(r_ok.stdout.split())
    isolated_store.assert_called_once()


def test_http_and_mcp_consistent_verification_and_threshold(isolated_store):
    fastapi = pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from upii.api.server import create_app
    from upii.mcp.config import MCPConfig
    from upii.mcp.service import MCPService

    client = TestClient(create_app(), base_url="http://127.0.0.1")

    # HTTP /ask with strict min_similarity -> abstains
    http_abs = client.post("/ask", json={"question": "cloud spend", "min_similarity": 0.99}).json()
    assert http_abs["found"] is False
    assert http_abs["verification"]["verified"] is True
    assert http_abs["verification"]["cited_count"] == 0

    # HTTP /ask answered
    http_ok = client.post("/ask", json={"question": "cloud spend", "min_similarity": 0.10}).json()
    assert http_ok["found"] is True
    assert http_ok["verification"]["verified"] is True
    assert http_ok["verification"]["citation_validity"] == 1.0
    assert http_ok["verification"]["groundedness_score"] == 1.0

    # MCP upii_ask with strict min_similarity -> abstains
    mcp_cfg = MCPConfig(enabled=True, tools={"upii_ask": True, "upii_search": True, "upii_list_sources": True})
    svc = MCPService(mcp_config=mcp_cfg)
    mcp_abs = svc.ask("cloud spend", min_similarity=0.99)
    assert mcp_abs["found"] is False
    assert mcp_abs["verification"]["verified"] is True

    # MCP upii_ask answered
    mcp_ok = svc.ask("cloud spend", min_similarity=0.10)
    assert mcp_ok["found"] is True
    assert mcp_ok["verification"]["verified"] is True
    assert set(mcp_ok["verification"].keys()) == set(http_ok["verification"].keys())
    assert set(mcp_ok["verification"]["sentences"][0].keys()) == set(http_ok["verification"]["sentences"][0].keys())


def test_format_verification_summary():
    v = verify_answer("CI runners cost roughly $900/month [1].", _chunks(), found=True, cited=[1], stripped_citations=[9])
    line = format_verification(v)
    assert line is not None
    assert line == ("Sources matched (1/1 sentences; stripped invalid citations [9]). "
                    "This compares words and does not prove a claim.")
    assert format_verification(v.to_dict()) == line
    assert "stripped invalid citations [9]" in line


def test_format_verification_says_when_nothing_could_be_checked():
    v = verify_answer("[1]", [Chunk(doc_hash="d", chunk_hash="c", text="Cloud spend is capped.",
                                    start_char=0, end_char=22)], found=True, cited=[1])
    expected = "Sources not matched (no sentence to check). This compares words and does not prove a claim."
    assert format_verification(v) == expected
    assert format_verification(v.to_dict()) == expected
