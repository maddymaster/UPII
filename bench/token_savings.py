#!/usr/bin/env python3
"""Token-savings bench: how many prompt tokens an answer model receives per question.

For a fixed question set over a public corpus (default: the committed ``demo_dataset/``),
it builds the answer prompt three ways and counts its tokens:

1. ``whole_corpus``: every document in full;
2. ``doc_rag``: the full documents behind UPII's retrieved passages (same retriever,
   whole documents instead of passages), in rank order;
3. ``upii``: exactly the passages ``upii ask`` sends
   (``SearchEngine().search(q, limit=rag_max_chunks, min_similarity=rag_min_similarity)``).

All three go through the same prompt template, ``LocalLLM._answer_prompt``, so only the
context differs. A question with no passage above the threshold is "not found": no model
is called, so UPII sends 0 tokens for it.

Token counter:
- ``--tokens estimate`` (default): chars/4, the same as ``estimate_tokens`` in
  ``upii.analysis.llm``. No model needed; deterministic.
- ``--tokens ollama --model NAME``: the local Ollama model's own ``prompt_eval_count``
  (``num_predict: 1``). Local only; exits non-zero if Ollama is not reachable.

Isolation: the corpus is ingested into a fresh temporary memory folder with default
settings (``Config()``, ignoring any ``.upii_config.yaml`` and ``UPII_LLM_PROVIDER``), which
is deleted afterwards. The user's own memory is never touched.

Output: ``bench/results/token_savings_REPORT.md`` and ``token_savings.json`` (gitignored).

One command::

    python bench/token_savings.py
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, fields
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Callable, Dict, List, Optional

_HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(_HERE)
for _p in (ROOT, os.path.join(ROOT, "src")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

DEFAULT_CORPUS = os.path.join(ROOT, "demo_dataset")
DEFAULT_OUT = os.path.join(_HERE, "results")

# (question, expected source file relative to the corpus; None = not in the corpus)
QUESTIONS = [
    ("What is the daily meal allowance when travelling?", "policies/travel_policy.md"),
    ("What did we agree with Marrowbank on alerts and reports?",
     "meetings/2025-09-15_customer_call_marrowbank.md"),
    ("What is the monthly cloud hosting budget from November 2025?",
     "finance/hosting_budget_revised_2025-10.md"),
    ("What caused the 14 October outage?", "engineering/postmortem_2025-10-14_outage.md"),
    ("How quickly must on-call respond to a page?", "engineering/oncall_runbook.md"),
    ("What are the success criteria for the Oriel Schools pilot?", "projects/oriel_pilot_plan.md"),
    ("When does the office move to the fourth floor?", "projects/office_move_plan.md"),
    ("For how long is production access granted?", "policies/it_access_policy.md"),
    ("Which engineering roles are we hiring for in Q4?", "projects/hiring_plan_q4.md"),
    ("Does a hub keep logging readings during a network outage?", "support/faq_hub_offline.md"),
    ("What is the capital of Australia?", None),
]


# -- counting -----------------------------------------------------------------
def estimate_tokens(text: str) -> int:
    """Count tokens in text using UPII's chars/4 heuristic."""
    from upii.analysis.llm import estimate_tokens as upii_estimate

    return upii_estimate(text)


def ollama_counter(model: str) -> Callable[[str], int]:
    """A counter that asks the local Ollama for the model's real prompt token count."""
    import ollama

    try:
        ollama.list()
    except Exception as e:
        raise SystemExit(f"Ollama is not reachable ({type(e).__name__}: {e}); "
                         "use --tokens estimate or start Ollama.")

    def count(prompt: str) -> int:
        num_ctx = max(4096, len(prompt) // 2)  # room for the whole-corpus prompt
        r = ollama.generate(model=model, prompt=prompt,
                            options={"num_predict": 1, "num_ctx": num_ctx, "temperature": 0})
        n = r.get("prompt_eval_count") if isinstance(r, dict) else getattr(r, "prompt_eval_count", None)
        if not n:
            raise SystemExit(f"Ollama returned no prompt_eval_count for model {model}.")
        return int(n)

    return count


# -- prompts ------------------------------------------------------------------
def answer_prompt(question: str, chunks) -> str:
    """UPII's own answer prompt for the local provider (no model is contacted)."""
    from upii.analysis.llm import LocalLLM

    return LocalLLM._answer_prompt(SimpleNamespace(use_gemini=False), question, chunks)


@dataclass
class Doc:
    """A single ingested document with its path, identifier and text content."""
    rel_path: str
    doc_id: str
    text: str


def as_chunks(docs: List[Doc]):
    """Whole documents shaped like retrieved passages, for the same prompt template."""
    from upii.core.types import Chunk

    return [Chunk(doc_hash=d.doc_id, chunk_hash=d.doc_id, text=d.text, start_char=0, end_char=len(d.text))
            for d in docs]


def doc_rag_docs(results, docs_by_id: Dict[str, Doc]) -> List[Doc]:
    """The distinct documents behind the retrieved passages, in first-seen rank order."""
    out, seen = [], set()
    for r in results:
        if r.doc_hash in docs_by_id and r.doc_hash not in seen:
            seen.add(r.doc_hash)
            out.append(docs_by_id[r.doc_hash])
    return out


def ratio(part: int, whole: int) -> Optional[float]:
    """Reduction of ``part`` against ``whole`` (0.9 = 90% fewer tokens)."""
    return None if not whole else round(1 - part / whole, 4)


# -- isolation + ingest -------------------------------------------------------
def use_fresh_memory(folder: str) -> None:
    """Default settings, all stores inside ``folder``; must run before any store is built."""
    from upii.core.config import Config, config

    fresh = Config()
    for f in fields(Config):
        setattr(config, f.name, getattr(fresh, f.name))
    config.llm_provider = "local"
    config.db_path = os.path.join(folder, "upii.db")
    config.vector_store_path = os.path.join(folder, "upii_vectors")
    config.staging_db_path = os.path.join(folder, "staging.db")
    os.chdir(folder)


def ingest(corpus: str) -> List[Doc]:
    """Ingest the corpus into a fresh store; return sorted list of Doc objects."""
    from upii.analysis.embeddings import Embedder
    from upii.ingestion.chunker import RecursiveChunker
    from upii.ingestion.loader import LocalLoader
    from upii.ingestion.pipeline import ingest_document
    from upii.storage.db import DB
    from upii.storage.vector import LocalVectorStore

    db = DB()
    db.init_db()
    store, chunker, embedder = LocalVectorStore(), RecursiveChunker(), Embedder()
    docs = []
    for doc in LocalLoader().load(corpus):
        res = ingest_document(doc, db, store, embedder, chunker, force=True)
        docs.append(Doc(rel_path=os.path.relpath(doc.path, corpus).replace(os.sep, "/"),
                        doc_id=res.doc_id, text=doc.content))
    return sorted(docs, key=lambda d: d.rel_path)


# -- run ----------------------------------------------------------------------
def measure(docs: List[Doc], corpus: str, count: Callable[[str], int], search: Callable,
            questions=QUESTIONS) -> Dict:
    """``docs`` is the ingested corpus; ``search(q)`` returns UPII's retrieved passages."""
    from upii.core.config import config

    docs_by_id = {d.doc_id: d for d in docs}
    rows = []
    for q, expected in questions:
        results = search(q)
        whole = count(answer_prompt(q, as_chunks(docs)))
        if results:
            rag_docs = doc_rag_docs(results, docs_by_id)
            doc_rag = count(answer_prompt(q, as_chunks(rag_docs)))
            upii = count(answer_prompt(q, results))
        else:  # not found: UPII calls no model, so nothing is sent
            rag_docs, doc_rag, upii = [], 0, 0
        upii_files = sorted({docs_by_id[r.doc_hash].rel_path for r in results if r.doc_hash in docs_by_id})
        rows.append({
            "question": q, "expected_source": expected, "found": bool(results),
            "passages": len(results), "documents": len(rag_docs),
            "expected_in_context": None if expected is None else expected in upii_files,
            "tokens": {"whole_corpus": whole, "doc_rag": doc_rag, "upii": upii},
            "reduction_vs_whole_corpus": ratio(upii, whole),
            "reduction_vs_doc_rag": ratio(upii, doc_rag) if results else None,
            "upii_sources": upii_files,
        })
    answered = [r for r in rows if r["found"]]

    def mean(key):
        return round(sum(r["tokens"][key] for r in answered) / len(answered), 1) if answered else None

    means = {k: mean(k) for k in ("whole_corpus", "doc_rag", "upii")}
    return {
        "corpus": {"path": os.path.relpath(corpus, ROOT) if corpus.startswith(ROOT) else corpus,
                   "files": len(docs), "characters": sum(len(d.text) for d in docs)},
        "settings": {"rag_max_chunks": config.rag_max_chunks, "rag_min_similarity": config.rag_min_similarity,
                     "embedding_model": getattr(config, "embedding_model", None)},
        "rows": rows,
        "summary": {
            "questions": len(rows), "answered": len(answered),
            "expected_source_in_context": sum(1 for r in rows if r["expected_in_context"]),
            "expected_source_questions": sum(1 for r in rows if r["expected_source"]),
            "mean_tokens_answered": means,
            "mean_reduction_vs_whole_corpus": ratio(means["upii"], means["whole_corpus"]) if answered else None,
            "mean_reduction_vs_doc_rag": ratio(means["upii"], means["doc_rag"]) if answered else None,
        },
    }



def _pct(x: Optional[float]) -> str:
    return "n/a" if x is None else f"{x * 100:.1f}%"


def report(result: Dict, meta: Dict) -> str:
    """Format the token-savings result as a Markdown report string."""
    c, s, st = result["corpus"], result["summary"], result["settings"]
    size = f"corpus {c['files']} files, {c['characters']} characters"
    lines = [
        "# Token-savings bench",
        "",
        f"- Commit: `{meta['commit']}`. Machine: {meta['machine']}. Run: {meta['when']}.",
        f"- Corpus: `{c['path']}` ({c['files']} files, {c['characters']} characters).",
        f"- Token counter: {meta['counter']}.",
        f"- Settings: rag_max_chunks {st['rag_max_chunks']}, rag_min_similarity {st['rag_min_similarity']}"
        " (defaults; any .upii_config.yaml is ignored).",
        "- Same prompt template for all three (`LocalLLM._answer_prompt`); only the context differs.",
        "- whole corpus = every document in full; doc-level RAG = the full documents behind UPII's"
        " retrieved passages; UPII = the passages `upii ask` sends.",
        "",
        "| # | Question | Whole corpus | Doc-level RAG | UPII | UPII vs whole | UPII vs doc RAG | Expected source in UPII context |",
        "|---|---|---:|---:|---:|---:|---:|---|",
    ]
    for i, r in enumerate(result["rows"], 1):
        t = r["tokens"]
        hit = "n/a (not in corpus)" if r["expected_source"] is None else ("yes" if r["expected_in_context"] else "no")
        if not r["found"]:
            hit += "; not found, no model call"
        lines.append(f"| {i} | {r['question']} | {t['whole_corpus']} | {t['doc_rag']} | {t['upii']} | "
                     f"{_pct(r['reduction_vs_whole_corpus'])} | {_pct(r['reduction_vs_doc_rag'])} | {hit} |")
    m = s["mean_tokens_answered"]
    lines += [
        "",
        f"## Summary ({size})",
        "",
        f"- Questions: {s['questions']}; answered (a passage passed the threshold): {s['answered']}.",
        f"- Mean prompt tokens over answered questions: whole corpus {m['whole_corpus']}, "
        f"doc-level RAG {m['doc_rag']}, UPII {m['upii']}.",
        f"- UPII vs whole corpus: {_pct(s['mean_reduction_vs_whole_corpus'])} fewer tokens ({size}).",
        f"- UPII vs doc-level RAG: {_pct(s['mean_reduction_vs_doc_rag'])} fewer tokens ({size}).",
        f"- Expected source in UPII's context: {s['expected_source_in_context']} of "
        f"{s['expected_source_questions']} questions.",
        "",
        "Ratios depend on corpus size: the whole-corpus prompt grows with the corpus, UPII's does not.",
        "",
    ]
    return "\n".join(lines)


def _commit() -> str:
    try:
        return subprocess.run(["git", "-C", ROOT, "rev-parse", "--short", "HEAD"], capture_output=True,
                              text=True, check=True).stdout.strip()
    except Exception:
        return "unknown"


def main(argv=None) -> int:
    """CLI entry point: ingest corpus, run token-savings bench, write report and JSON."""
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--corpus", default=DEFAULT_CORPUS, help="corpus folder (default: demo_dataset/)")
    ap.add_argument("--out", default=DEFAULT_OUT, help="output folder (default: bench/results/, gitignored)")
    ap.add_argument("--tokens", choices=["estimate", "ollama"], default="estimate", help="token counter")
    ap.add_argument("--model", help="Ollama model for --tokens ollama")
    args = ap.parse_args(argv)

    corpus, out = os.path.abspath(args.corpus), os.path.abspath(args.out)
    if not os.path.isdir(corpus):
        print(f"Corpus folder not found: {corpus}", file=sys.stderr)
        return 2
    if args.tokens == "ollama":
        if not args.model:
            print("--tokens ollama needs --model NAME", file=sys.stderr)
            return 2
        count, counter = ollama_counter(args.model), f"Ollama prompt_eval_count, model {args.model}"
    else:
        count, counter = estimate_tokens, "estimate (characters / 4, as upii's estimate_tokens)"

    from upii.core.config import Config, config as _cfg

    saved = {f.name: getattr(_cfg, f.name) for f in fields(Config)}
    cwd, tmp = os.getcwd(), tempfile.mkdtemp(prefix="upii-token-bench-")
    try:
        use_fresh_memory(tmp)
        docs = ingest(corpus)
        from upii.analysis.search import SearchEngine
        from upii.core.config import config

        engine = SearchEngine()
        result = measure(docs, corpus, count, lambda q: engine.search(
            q, limit=config.rag_max_chunks, min_similarity=config.rag_min_similarity))
    finally:
        os.chdir(cwd)
        for name, value in saved.items():  # leave the caller's settings as they were
            setattr(_cfg, name, value)
        shutil.rmtree(tmp, ignore_errors=True)

    meta = {"commit": _commit(), "counter": counter,
            "machine": f"{platform.system()} {platform.machine()}, Python {platform.python_version()}",
            "when": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")}
    os.makedirs(out, exist_ok=True)
    text = report(result, meta)
    with open(os.path.join(out, "token_savings_REPORT.md"), "w") as fh:
        fh.write(text)
    with open(os.path.join(out, "token_savings.json"), "w") as fh:
        json.dump({"meta": meta, **result}, fh, indent=2)
    print(text)
    print(f"report: {os.path.join(out, 'token_savings_REPORT.md')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
