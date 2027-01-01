#!/usr/bin/env python3
"""Reproducible live demo for attributed synthesis and answer verification.

Uses only synthetic data in a temporary directory (no user files touched).
Demonstrates:
  1. Citation-grounded answer with deterministic verification
  2. Multi-source synthesis citing two documents
  3. Off-corpus abstention at the retrieval-confidence threshold (no model call)
  4. In-domain unanswerable abstention via the model's NOT_FOUND token
  5. Per-call --min-similarity threshold override
  6. Source matching: an invented citation ([99]) is removed, an unsupported claim is not matched

Usage:
    PYTHONPATH=src python scripts/demo_attributed_synthesis.py --model qwen3.6:35b-a3b-mtp-q4_K_M
"""
from __future__ import annotations

import argparse
import os
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

from upii.analysis.embeddings import Embedder
from upii.analysis.llm import LocalLLM
from upii.analysis.search import SearchEngine
from upii.analysis.verification import sanitize_citations, verify_answer
from upii.cli import format_verification
from upii.core.config import config
from upii.core.errors import ModelUnavailableError
from upii.ingestion.chunker import RecursiveChunker
from upii.ingestion.loader import LocalLoader
from upii.ingestion.pipeline import ingest_documents
from upii.storage.db import DB
from upii.storage.vector import LocalVectorStore

SYNTHETIC_DOCS = {
    "cloud_costs.md": (
        "# Cloud Costs (Synthetic)\n\n"
        "CI runners are the bulk of cloud spend at roughly $900/month.\n"
        "There is no inference cost because all models run locally on the user's device.\n"
    ),
    "financials.md": (
        "# Financial Guardrails (Synthetic)\n\n"
        "Our monthly cloud spend is capped at $1,500; anything above that needs sign-off.\n"
        "Quarterly offsites have a separate $20,000 budget.\n"
    ),
    "architecture.md": (
        "# Storage Architecture (Synthetic)\n\n"
        "Document and chunk metadata (paths, hashes, offsets) live in a SQLite database.\n"
        "Embeddings are stored locally in LanceDB.\n"
    ),
}


def _ask_one(engine: SearchEngine, llm: LocalLLM, doc_names: dict, question: str, min_sim: float) -> None:
    print(f"Q: {question}  (min_similarity={min_sim})")
    chunks = engine.search(question, limit=config.rag_max_chunks, min_similarity=min_sim)
    if not chunks:
        print("A: Not found in your memory. (abstained at retrieval threshold; no model called)")
        print()
        return
    try:
        ans = llm.answer(question, chunks)
    except ModelUnavailableError as e:
        sys.exit(f"The local model did not answer, so there is nothing to show. {e}")
    print(f"A: {ans.text}")
    print(f"   found={ans.found}  cited={ans.cited}")
    if ans.found and ans.cited:
        for n in ans.cited:
            name = doc_names.get(chunks[n - 1].doc_hash, chunks[n - 1].doc_hash)
            print(f"   [{n}] {name}")
    ver_line = format_verification(ans.verification)
    if ver_line:
        print(f"   {ver_line}")
    print()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", default="qwen3.6:35b-a3b-mtp-q4_K_M")
    args = parser.parse_args()

    saved = (config.db_path, config.vector_store_path, config.llm_model, config.llm_provider, config.rag_min_similarity)
    # Windows keeps the vector store lock file open, so a leftover folder must not hide the result.
    with tempfile.TemporaryDirectory(prefix="upii_attribution_demo_", ignore_cleanup_errors=True) as tmp:
        corpus = Path(tmp) / "corpus"
        corpus.mkdir()
        for name, body in SYNTHETIC_DOCS.items():
            (corpus / name).write_text(body, encoding="utf-8")

        config.db_path = os.path.join(tmp, "demo.db")
        config.vector_store_path = os.path.join(tmp, "vectors")
        config.llm_model = args.model
        config.llm_provider = "local"
        config.rag_min_similarity = 0.20

        db = DB()
        db.init_db()
        ingest_documents(LocalLoader().load(str(corpus)), db, LocalVectorStore(), Embedder(), RecursiveChunker())

        import sqlite3
        doc_names = {}
        with sqlite3.connect(config.db_path) as conn:
            for doc_id, chash, spath in conn.execute("SELECT doc_id, content_hash, source_path FROM documents"):
                b = os.path.basename(spath or "")
                if doc_id:
                    doc_names[doc_id] = b
                if chash:
                    doc_names[chash] = b

        engine = SearchEngine()
        llm = LocalLLM(provider="local")
        print(f"=== UPII Attributed Synthesis & Verification Demo (model: {llm.model_label()}) ===\n")

        print("--- 1. Grounded single-source answer ---")
        _ask_one(engine, llm, doc_names, "Which database stores document and chunk metadata?", 0.20)

        print("--- 2. Multi-source synthesis ---")
        _ask_one(engine, llm, doc_names, "What is our CI spend and what is our monthly cloud cap?", 0.20)

        print("--- 3. Off-corpus abstention (retrieval threshold) ---")
        _ask_one(engine, llm, doc_names, "What is the capital of Australia?", 0.20)

        print("--- 4. In-domain unanswerable abstention (model NOT_FOUND) ---")
        _ask_one(engine, llm, doc_names, "How much did we spend on cloud services last quarter?", 0.20)

        print("--- 5. Configurable min_similarity override (0.95) ---")
        _ask_one(engine, llm, doc_names, "Which database stores document and chunk metadata?", 0.95)

        print("--- 6. Invented citation removed, sources not matched ---")
        sample_chunks = engine.search("cloud spend", limit=2, min_similarity=0.10)
        bad_raw = "CI runners cost $900/month [1], and the moon is made of green cheese [99]."
        cleaned, valid, stripped = sanitize_citations(bad_raw, len(sample_chunks))
        v = verify_answer(cleaned, sample_chunks, found=True, cited=valid, stripped_citations=stripped)
        print(f"Constructed text: {bad_raw}")
        print(f"Sanitized text:   {cleaned}")
        print(f"Stripped invalid: {stripped}")
        print(format_verification(v))

    config.db_path, config.vector_store_path, config.llm_model, config.llm_provider, config.rag_min_similarity = saved


if __name__ == "__main__":
    main()
