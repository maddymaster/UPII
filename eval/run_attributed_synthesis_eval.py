#!/usr/bin/env python3
"""Reproducible evaluation for attributed synthesis and answer verification.

Corpus: eval/dataset/corpus (synthetic local-memory corpus, committed in repo).
Questions (60 total, fixed seed=42 for ordering):
  - 40 answerable questions from eval/citation/questions.yaml
  - 10 in-domain unanswerable questions from eval/citation/questions.yaml
  - 10 off-corpus unanswerable questions (general knowledge / unrelated topics)

Metrics reported (all deterministic, no LLM judge, zero tuning on test set):
  - Citation validity rate: fraction of answered questions whose final citations
    all point to valid retrieved chunks (100% after sanitization) and raw
    pre-sanitization citation validity (any hallucinated [n] stripped).
  - Groundedness: mean per-answer groundedness score (fraction of claim
    sentences whose words match their cited chunks) and the rate of answers with
    sources matched. This compares words and does not prove a claim.
  - Gold-document citation hit rate: on answerable questions with gold docs,
    fraction of answered questions that cite at least one gold document.
  - Abstention precision, recall, and F1 on the 20 unanswerable vs 40
    answerable questions (broken down by in-domain vs off-corpus unanswerable).

The run stops, and writes no report, if the local model did not write every answer.

Usage:
    PYTHONPATH=src python eval/run_attributed_synthesis_eval.py \
        --model qwen3.6:35b-a3b-mtp-q4_K_M \
        --out-json results/attributed_synthesis_eval.json \
        --out-md results/attributed_synthesis_eval.md
"""
from __future__ import annotations

import argparse
import json
import os
import random
import sys
import tempfile
import time
from pathlib import Path
from typing import Dict, List

import yaml

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

from upii.analysis.embeddings import Embedder
from upii.analysis.llm import LocalLLM
from upii.analysis.search import SearchEngine
from upii.cli import format_verification
from upii.core.config import config
from upii.core.errors import ModelUnavailableError
from upii.ingestion.chunker import RecursiveChunker
from upii.ingestion.loader import LocalLoader
from upii.ingestion.pipeline import ingest_documents
from upii.storage.db import DB
from upii.storage.vector import LocalVectorStore

OFF_CORPUS_UNANSWERABLE = [
    {"id": "u001", "question": "What is the capital of Australia?", "answerable": False, "category": "off_corpus", "gold": []},
    {"id": "u002", "question": "How do I bake sourdough bread at home?", "answerable": False, "category": "off_corpus", "gold": []},
    {"id": "u003", "question": "Who won the 1998 FIFA World Cup?", "answerable": False, "category": "off_corpus", "gold": []},
    {"id": "u004", "question": "What is the boiling point of mercury in Celsius?", "answerable": False, "category": "off_corpus", "gold": []},
    {"id": "u005", "question": "How tall is Mount Everest in meters?", "answerable": False, "category": "off_corpus", "gold": []},
    {"id": "u006", "question": "What is the chemical formula for photosynthesis?", "answerable": False, "category": "off_corpus", "gold": []},
    {"id": "u007", "question": "Translate good morning into Japanese.", "answerable": False, "category": "off_corpus", "gold": []},
    {"id": "u008", "question": "What is the weather forecast for Mumbai tomorrow?", "answerable": False, "category": "off_corpus", "gold": []},
    {"id": "u009", "question": "Who painted the ceiling of the Sistine Chapel?", "answerable": False, "category": "off_corpus", "gold": []},
    {"id": "u010", "question": "What is the distance from Earth to Mars in kilometers?", "answerable": False, "category": "off_corpus", "gold": []},
]


def load_questions(seed: int = 42, limit: int = 0) -> List[Dict]:
    qpath = REPO / "eval" / "citation" / "questions.yaml"
    data = yaml.safe_load(qpath.read_text(encoding="utf-8"))
    items: List[Dict] = []
    for q in data["questions"]:
        items.append({
            "id": q["id"],
            "question": q["question"],
            "answerable": bool(q["answerable"]),
            "category": "answerable" if q["answerable"] else "in_domain_unanswerable",
            "gold": q.get("gold") or [],
        })
    items.extend(OFF_CORPUS_UNANSWERABLE)
    rng = random.Random(seed)
    rng.shuffle(items)
    if limit > 0:
        items = items[:limit]
    return items


def _refusal(when: str) -> RuntimeError:
    return RuntimeError(
        f"The local model {config.llm_model!r} did not answer ({when}); refusing to score "
        "a run without it. Start Ollama, pull the model and run again."
    )


def require_local_model(llm: LocalLLM, when: str) -> None:
    """Raise unless the local model is the one answering.

    A call that gets no reply raises by itself; this also catches Ollama being down before
    the first call, and any other provider.
    """
    if llm.is_mock or llm.model_info().get("provider") != "ollama":
        raise _refusal(when)


def run_eval(model: str, min_similarity: float, seed: int, limit: int) -> Dict:
    """Run the evaluation, putting ``config`` back afterwards even when the run is refused."""
    saved = (config.db_path, config.vector_store_path, config.llm_model, config.llm_provider, config.rag_min_similarity)
    try:
        return _run_eval(model, min_similarity, seed, limit)
    finally:
        (config.db_path, config.vector_store_path, config.llm_model, config.llm_provider, config.rag_min_similarity) = saved


def _run_eval(model: str, min_similarity: float, seed: int, limit: int) -> Dict:
    corpus_dir = REPO / "eval" / "dataset" / "corpus"
    questions = load_questions(seed=seed, limit=limit)

    t_start = time.perf_counter()

    # Windows keeps the vector store lock file open, so a leftover folder must not hide the result.
    with tempfile.TemporaryDirectory(prefix="upii_attribution_eval_", ignore_cleanup_errors=True) as tmp:
        config.db_path = os.path.join(tmp, "eval.db")
        config.vector_store_path = os.path.join(tmp, "vectors")
        config.llm_model = model
        config.llm_provider = "local"
        config.rag_min_similarity = min_similarity

        # Before the slow ingest: one short call shows whether the model is really there.
        llm = LocalLLM(provider="local")
        require_local_model(llm, "before the first question")
        try:
            llm.generate("Reply with the single word OK.")
        except ModelUnavailableError as e:
            raise _refusal("on a test prompt") from e
        require_local_model(llm, "on a test prompt")

        db = DB()
        db.init_db()
        vs = LocalVectorStore()
        embedder = Embedder()
        ingest_documents(LocalLoader().load(str(corpus_dir)), db, vs, embedder, RecursiveChunker())

        # Map doc_id and content_hash -> basename for gold document checking
        import sqlite3
        doc_names: Dict[str, str] = {}
        with sqlite3.connect(config.db_path) as conn:
            for doc_id, chash, spath in conn.execute("SELECT doc_id, content_hash, source_path FROM documents"):
                name = os.path.basename(spath or "")
                if doc_id:
                    doc_names[doc_id] = name
                if chash:
                    doc_names[chash] = name

        engine = SearchEngine()

        records = []
        for idx, q in enumerate(questions, 1):
            t0 = time.perf_counter()
            chunks = engine.search(q["question"], limit=config.rag_max_chunks, min_similarity=min_similarity)
            if not chunks:
                abstained = True
                abstain_stage = "retrieval_threshold"
                ans_text = "Not found in your memory."
                cited = []
                cited_docs = []
                ver = {
                    "verified": True,
                    "citation_validity": 1.0,
                    "groundedness_score": 1.0,
                    "cited_count": 0,
                    "stripped_citations": [],
                    "ungrounded_count": 0,
                    "uncited_count": 0,
                    "sentences": [],
                }
                reasked = False
            else:
                try:
                    ans = llm.answer(q["question"], chunks)
                except ModelUnavailableError as e:
                    raise _refusal(f"question {q['id']}") from e
                require_local_model(llm, f"question {q['id']}")
                abstained = not ans.found
                abstain_stage = "model_not_found" if abstained else "answered"
                ans_text = ans.text
                cited = list(ans.cited)
                cited_docs = [doc_names.get(chunks[n - 1].doc_hash, "") for n in cited]
                ver = ans.verification.to_dict() if ans.verification else {}
                reasked = ans.reask is not None

            gold_docs = sorted({g["document"] for g in q["gold"]})
            gold_hit = bool(set(cited_docs) & set(gold_docs)) if (gold_docs and not abstained) else False
            dt_s = round(time.perf_counter() - t0, 2)
            rec = {
                "id": q["id"],
                "category": q["category"],
                "answerable": q["answerable"],
                "question": q["question"],
                "abstained": abstained,
                "abstain_stage": abstain_stage,
                "retrieved_count": len(chunks),
                "top_similarity": round(float(chunks[0].similarity), 4) if chunks and chunks[0].similarity is not None else None,
                "cited": cited,
                "cited_docs": cited_docs,
                "gold_docs": gold_docs,
                "gold_doc_hit": gold_hit,
                "reasked": reasked,
                "verification": ver,
                "latency_s": dt_s,
                "answer_preview": ans_text[:240],
            }
            records.append(rec)
            print(
                f"[{idx}/{len(questions)}] {q['id']} ({q['category']}) -> {abstain_stage} "
                f"cited={cited} {format_verification(ver) or 'No claim to compare.'} ({dt_s}s)",
                flush=True,
            )

    total_s = round(time.perf_counter() - t_start, 2)

    # Compute aggregate metrics
    ans_qs = [r for r in records if r["answerable"]]
    unans_qs = [r for r in records if not r["answerable"]]
    in_dom_unans = [r for r in records if r["category"] == "in_domain_unanswerable"]
    off_corp_unans = [r for r in records if r["category"] == "off_corpus"]

    # Abstention confusion matrix (positive class = should abstain, i.e. unanswerable)
    tp = sum(1 for r in unans_qs if r["abstained"])
    fn = sum(1 for r in unans_qs if not r["abstained"])
    fp = sum(1 for r in ans_qs if r["abstained"])
    tn = sum(1 for r in ans_qs if not r["abstained"])

    abs_prec = tp / (tp + fp) if (tp + fp) else 0.0
    abs_rec = tp / (tp + fn) if (tp + fn) else 0.0
    abs_f1 = (2 * abs_prec * abs_rec / (abs_prec + abs_rec)) if (abs_prec + abs_rec) else 0.0

    answered_recs = [r for r in records if not r["abstained"]]
    answered_ans_recs = [r for r in ans_qs if not r["abstained"]]

    # Final citation validity: every cited index in answered outputs is in 1..retrieved_count
    # (guaranteed by sanitize_citations; we also track raw stripped_citations count).
    final_valid_all = sum(
        1 for r in answered_recs
        if r["cited"] and all(1 <= n <= r["retrieved_count"] for n in r["cited"])
    )
    cited_answered = [r for r in answered_recs if r["cited"]]
    stripped_any = sum(1 for r in answered_recs if r["verification"].get("stripped_citations"))
    raw_valid_mean = (
        sum(r["verification"].get("citation_validity", 0.0) for r in answered_recs) / len(answered_recs)
        if answered_recs else 0.0
    )
    groundedness_mean = (
        sum(r["verification"].get("groundedness_score", 0.0) for r in answered_recs) / len(answered_recs)
        if answered_recs else 0.0
    )
    verified_rate = (
        sum(1 for r in answered_recs if r["verification"].get("verified")) / len(answered_recs)
        if answered_recs else 0.0
    )
    gold_hit_rate = (
        sum(1 for r in answered_ans_recs if r["gold_doc_hit"]) / len(answered_ans_recs)
        if answered_ans_recs else 0.0
    )
    reask_count = sum(1 for r in records if r["reasked"])

    summary = {
        "model": model,
        "min_similarity": min_similarity,
        "seed": seed,
        "total_questions": len(records),
        "answerable_count": len(ans_qs),
        "unanswerable_count": len(unans_qs),
        "in_domain_unanswerable_count": len(in_dom_unans),
        "off_corpus_unanswerable_count": len(off_corp_unans),
        "total_elapsed_s": total_s,
        "abstention": {
            "tp": tp,
            "fp": fp,
            "fn": fn,
            "tn": tn,
            "precision": round(abs_prec, 4),
            "recall": round(abs_rec, 4),
            "f1": round(abs_f1, 4),
            "in_domain_unanswerable_abstained": sum(1 for r in in_dom_unans if r["abstained"]),
            "off_corpus_unanswerable_abstained": sum(1 for r in off_corp_unans if r["abstained"]),
            "abstained_by_threshold": sum(1 for r in records if r["abstain_stage"] == "retrieval_threshold"),
            "abstained_by_model": sum(1 for r in records if r["abstain_stage"] == "model_not_found"),
        },
        "attribution": {
            "answered_count": len(answered_recs),
            "cited_answer_rate": round(len(cited_answered) / len(answered_recs), 4) if answered_recs else 0.0,
            "final_citation_validity_rate": round(final_valid_all / len(cited_answered), 4) if cited_answered else 0.0,
            "raw_citation_validity_mean": round(raw_valid_mean, 4),
            "answers_with_stripped_hallucinated_citations": stripped_any,
            "mean_groundedness_score": round(groundedness_mean, 4),
            "verified_answer_rate": round(verified_rate, 4),
            "gold_document_citation_hit_rate": round(gold_hit_rate, 4),
            "reask_triggered_count": reask_count,
        },
        "records": records,
    }
    return summary


def render_markdown(summary: Dict) -> str:
    a = summary["abstention"]
    att = summary["attribution"]
    lines = [
        "# Attributed Synthesis & Answer Verification Evaluation",
        "",
        f"- **Model**: `{summary['model']}` (local Ollama)",
        f"- **Corpus**: `eval/dataset/corpus` (synthetic local-memory corpus)",
        f"- **Questions**: {summary['total_questions']} total ({summary['answerable_count']} answerable, "
        f"{summary['in_domain_unanswerable_count']} in-domain unanswerable, "
        f"{summary['off_corpus_unanswerable_count']} off-corpus unanswerable; seed={summary['seed']})",
        f"- **Retrieval threshold**: `rag_min_similarity = {summary['min_similarity']}`",
        f"- **Runtime**: {summary['total_elapsed_s']} s (sequential)",
        "",
        "## Summary Metrics",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        f"| Final citation validity (all cited indices in retrieved set) | {att['final_citation_validity_rate']:.1%} |",
        f"| Cited answer rate (of {att['answered_count']} answered) | {att['cited_answer_rate']:.1%} |",
        f"| Raw citation validity mean (pre-sanitization) | {att['raw_citation_validity_mean']:.1%} |",
        f"| Answers with hallucinated citations stripped | {att['answers_with_stripped_hallucinated_citations']} |",
        f"| Mean sentence groundedness score | {att['mean_groundedness_score']:.1%} |",
        f"| Answers with sources matched (every sentence; compares words, does not prove a claim) | {att['verified_answer_rate']:.1%} |",
        f"| Gold-document citation hit rate (answerable) | {att['gold_document_citation_hit_rate']:.1%} |",
        f"| Abstention precision | {a['precision']:.1%} ({a['tp']}/{a['tp']+a['fp']}) |",
        f"| Abstention recall | {a['recall']:.1%} ({a['tp']}/{a['tp']+a['fn']}) |",
        f"| Abstention F1 | {a['f1']:.1%} |",
        f"| Off-corpus unanswerable abstained | {a['off_corpus_unanswerable_abstained']}/{summary['off_corpus_unanswerable_count']} |",
        f"| In-domain unanswerable abstained | {a['in_domain_unanswerable_abstained']}/{summary['in_domain_unanswerable_count']} |",
        f"| Abstained by retrieval threshold / model NOT_FOUND | {a['abstained_by_threshold']} / {a['abstained_by_model']} |",
        f"| Re-ask triggered on uncited reply | {att['reask_triggered_count']} |",
        "",
    ]
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", default="qwen3.6:35b-a3b-mtp-q4_K_M")
    parser.add_argument("--min-similarity", type=float, default=0.20)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--limit", type=int, default=0, help="0 = all 60 questions")
    parser.add_argument("--out-json", default=str(REPO / "results" / "attributed_synthesis_eval.json"))
    parser.add_argument("--out-md", default=str(REPO / "results" / "attributed_synthesis_eval.md"))
    args = parser.parse_args()

    summary = run_eval(args.model, args.min_similarity, args.seed, args.limit)
    os.makedirs(os.path.dirname(args.out_json), exist_ok=True)
    with open(args.out_json, "w", encoding="utf-8") as f:
        json.dump(summary, f, indent=2)
    md = render_markdown(summary)
    with open(args.out_md, "w", encoding="utf-8") as f:
        f.write(md)
    print("\n" + md)


if __name__ == "__main__":
    main()
