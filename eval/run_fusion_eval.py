#!/usr/bin/env python3
"""Multi-signal fusion dev/test evaluation for UPII ContextRehydrator v2 (D-1).

Protocol (strict dev/test separation, zero test leakage):
1. Ingest eval/fusion/corpus/ (198 docs with frontmatter dates) into an isolated
   temporary index.
2. Grid-search (w_temporal, w_relational) on the DEV split ONLY (40 queries),
   with w_semantic=1.0. Select (w_t*, w_r*) maximizing dev MRR (tie-break: dev
   Recall@1, dev nDCG@10, smaller total boost weight).
3. Evaluate the HELD-OUT TEST split ONCE (80 queries) across 4 ablations:
   - Semantic-only:         (1.0, 0.0,  0.0)
   - Semantic + Temporal:   (1.0, w_t*, 0.0)
   - Semantic + Relational: (1.0, 0.0,  w_r*)
   - Full Multi-Signal:     (1.0, w_t*, w_r*)
4. Report Recall@1, Recall@5, Recall@10, MRR, nDCG@10, per-category breakdown,
   10,000-resample paired bootstrap 95% CIs on deltas, and two-sided paired
   permutation p-values.

Writes eval/results/fusion_REPORT.md and eval/results/fusion_results.json.
"""

from __future__ import annotations

import json
import os
import random
import shutil
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Dict, List

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from eval import metrics  # noqa: E402

HERE = Path(__file__).resolve().parent
FUSION_DIR = HERE / "fusion"
CORPUS_DIR = FUSION_DIR / "corpus"
QUERIES_PATH = FUSION_DIR / "queries.json"
RESULTS_DIR = HERE / "results"

TEMP_GRID = (0.0, 0.10, 0.20, 0.25, 0.35)
REL_GRID = (0.0, 0.10, 0.15, 0.20, 0.25, 0.35)
KS = (1, 5, 10)
# Anchor date of eval/fusion/generate_benchmark.py (ref_date). Recency is scored
# against this instant, read as local midnight, so results do not drift with the calendar.
BENCHMARK_ANCHOR = datetime(2026, 12, 30)


def ingest_isolated(index_dir: Path) -> Dict[str, List[str]]:
    from upii.core.config import config
    from upii.analysis.embeddings import Embedder
    from upii.ingestion.chunker import RecursiveChunker
    from upii.ingestion.loader import LocalLoader
    from upii.ingestion.pipeline import ingest_documents
    from upii.storage.db import DB
    from upii.storage.vector import LocalVectorStore

    config.db_path = str(index_dir / "upii.db")
    config.vector_store_path = str(index_dir / "vectors")

    db = DB()
    db.init_db()
    vs = LocalVectorStore()
    embedder = Embedder()
    chunker = RecursiveChunker()
    loader = LocalLoader()

    docs = []
    for p in sorted(CORPUS_DIR.glob("doc_*.md")):
        docs.extend(loader.load(str(p)))
    ingest_documents(docs, db, vs, embedder, chunker)

    conn = db.get_connection()
    rows = conn.execute(
        "SELECT d.source_path, c.chunk_id FROM documents d JOIN chunks c ON d.doc_id = c.doc_id"
    ).fetchall()
    conn.close()
    by_source: Dict[str, List[str]] = {}
    for path, cid in rows:
        by_source.setdefault(os.path.basename(path), []).append(cid)
    return by_source


def eval_queries(
    rehydrator,
    queries: List[dict],
    by_source: Dict[str, List[str]],
    w_temp: float,
    w_rel: float,
) -> List[Dict[str, float]]:
    weights = {"semantic": 1.0, "temporal": w_temp, "relational": w_rel}
    per_q = []
    for q in queries:
        relevant = []
        for src in q["gold_sources"]:
            relevant.extend(by_source[src])
        ranked_chunks = rehydrator.rehydrate(q["query"], limit=max(KS), weights=weights)
        ranked = metrics.dedup_preserve_order(c.chunk_hash for c in ranked_chunks)
        per_q.append({
            "id": q["id"],
            "category": q["category"],
            "subcategory": q.get("subcategory", ""),
            "recall@1": metrics.recall_at_k(ranked, relevant, 1),
            "recall@5": metrics.recall_at_k(ranked, relevant, 5),
            "recall@10": metrics.recall_at_k(ranked, relevant, 10),
            "mrr": metrics.reciprocal_rank(ranked, relevant),
            "ndcg@10": metrics.ndcg_at_k(ranked, relevant, 10),
        })
    return per_q


def summarize(rows: List[Dict[str, float]]) -> Dict[str, float]:
    keys = ("recall@1", "recall@5", "recall@10", "mrr", "ndcg@10")
    return {k: round(metrics.mean(r[k] for r in rows), 4) for k in keys}


def paired_stats(
    base_rows: List[Dict[str, float]],
    fused_rows: List[Dict[str, float]],
    metric_key: str,
    n_resamples: int = 10000,
    seed: int = 42,
) -> Dict[str, float]:
    diffs = [f[metric_key] - b[metric_key] for b, f in zip(base_rows, fused_rows)]
    n = len(diffs)
    obs = sum(diffs) / n
    rng = random.Random(seed)

    boot = []
    for _ in range(n_resamples):
        boot.append(sum(diffs[rng.randrange(n)] for _ in range(n)) / n)
    boot.sort()
    ci_lo = boot[int(0.025 * n_resamples)]
    ci_hi = boot[int(0.975 * n_resamples)]

    extreme = 0
    for _ in range(n_resamples):
        s = sum((d if rng.getrandbits(1) else -d) for d in diffs) / n
        if abs(s) >= abs(obs) - 1e-12:
            extreme += 1
    p_val = (extreme + 1) / (n_resamples + 1)

    wins = sum(1 for d in diffs if d > 1e-12)
    losses = sum(1 for d in diffs if d < -1e-12)
    return {
        "delta": round(obs, 4),
        "ci95_lo": round(ci_lo, 4),
        "ci95_hi": round(ci_hi, 4),
        "p_value": round(p_val, 5),
        "wins": wins,
        "losses": losses,
        "ties": n - wins - losses,
    }


def main() -> int:
    data = json.loads(QUERIES_PATH.read_text())
    all_q = data["queries"]
    dev_q = [q for q in all_q if q["split"] == "dev"]
    test_q = [q for q in all_q if q["split"] == "test"]

    from upii.core import timeutil
    timeutil.set_now_override(timeutil.document_datetime_to_naive_utc(BENCHMARK_ANCHOR))
    tmp_dir = Path(tempfile.mkdtemp(prefix="upii_fusion_eval_"))
    try:
        by_source = ingest_isolated(tmp_dir)
        from upii.analysis.rehydration import ContextRehydrator
        from upii.storage.db import DB

        db = DB()
        conn = db.get_connection()
        n_chunks = conn.execute("SELECT COUNT(DISTINCT chunk_id) FROM chunks").fetchone()[0]
        n_entities = conn.execute("SELECT COUNT(*) FROM entities").fetchone()[0]
        n_edges = conn.execute("SELECT COUNT(*) FROM entity_edges").fetchone()[0]
        conn.close()

        reh = ContextRehydrator()

        # 1. Tune (w_temporal, w_relational) on DEV ONLY
        dev_grid = []
        for wt in TEMP_GRID:
            for wr in REL_GRID:
                rows = eval_queries(reh, dev_q, by_source, wt, wr)
                dev_grid.append({"w_temporal": wt, "w_relational": wr, **summarize(rows)})

        best_dev = max(
            dev_grid,
            key=lambda r: (r["mrr"], r["recall@1"], r["ndcg@10"], -(r["w_temporal"] + r["w_relational"])),
        )
        wt_star = best_dev["w_temporal"]
        wr_star = best_dev["w_relational"]

        # 2. Evaluate held-out TEST ONCE across all 4 ablations
        t_sem_rows = eval_queries(reh, test_q, by_source, 0.0, 0.0)
        t_tmp_rows = eval_queries(reh, test_q, by_source, wt_star, 0.0)
        t_rel_rows = eval_queries(reh, test_q, by_source, 0.0, wr_star)
        t_all_rows = eval_queries(reh, test_q, by_source, wt_star, wr_star)
        from upii.core.config import config as live_cfg
        t_ship_rows = eval_queries(reh, test_q, by_source, live_cfg.fusion_weight_temporal, live_cfg.fusion_weight_relational)

        t_sem = summarize(t_sem_rows)
        t_tmp = summarize(t_tmp_rows)
        t_rel = summarize(t_rel_rows)
        t_all = summarize(t_all_rows)
        t_ship = summarize(t_ship_rows)

        metric_keys = ("recall@1", "recall@5", "recall@10", "mrr", "ndcg@10")
        stats_full_vs_sem = {k: paired_stats(t_sem_rows, t_all_rows, k) for k in metric_keys}
        stats_rel_vs_sem = {k: paired_stats(t_sem_rows, t_rel_rows, k) for k in metric_keys}
        stats_tmp_vs_sem = {k: paired_stats(t_sem_rows, t_tmp_rows, k) for k in metric_keys}
        stats_full_vs_tmp = {k: paired_stats(t_tmp_rows, t_all_rows, k) for k in metric_keys}
        stats_ship_vs_sem = {k: paired_stats(t_sem_rows, t_ship_rows, k) for k in metric_keys}

        categories = ("multi_entity", "single_entity", "time_sensitive", "general_or_broad")
        by_cat = {}
        for cat in categories:
            b_sub = [r for r in t_sem_rows if r["category"] == cat]
            f_sub = [r for r in t_all_rows if r["category"] == cat]
            s_sub = [r for r in t_ship_rows if r["category"] == cat]
            by_cat[cat] = {
                "shipped_defaults": summarize(s_sub),
                "shipped_mrr_stats": paired_stats(b_sub, s_sub, "mrr"),
                "shipped_r1_stats": paired_stats(b_sub, s_sub, "recall@1"),
                "n": len(b_sub),
                "semantic_only": summarize(b_sub),
                "fusion": summarize(f_sub),
                "mrr_stats": paired_stats(b_sub, f_sub, "mrr"),
                "r1_stats": paired_stats(b_sub, f_sub, "recall@1"),
            }

        results = {
            "corpus_docs": data["corpus_docs"],
            "corpus_fingerprint": data["corpus_fingerprint"],
            "indexed_chunks": n_chunks,
            "indexed_entities": n_entities,
            "indexed_edges": n_edges,
            "split_counts": data["counts"],
            "dev_grid": dev_grid,
            "selected_weights": {"semantic": 1.0, "temporal": wt_star, "relational": wr_star},
            "test_ablations": {
                "semantic_only": t_sem,
                "semantic_plus_temporal": t_tmp,
                "semantic_plus_relational": t_rel,
                "shipped_defaults": t_ship,
                "full_fusion": t_all,
            },
            "test_paired_stats": {
                "full_vs_semantic": stats_full_vs_sem,
                "relational_vs_semantic": stats_rel_vs_sem,
                "temporal_vs_semantic": stats_tmp_vs_sem,
                "full_vs_semantic_plus_temporal": stats_full_vs_tmp,
                "shipped_defaults_vs_semantic": stats_ship_vs_sem,
            },
            "test_by_category": by_cat,
        }

        lines = [
            "# Multi-Signal Fusion Evaluation (D-1)",
            "",
            f"Corpus: **{data['corpus_docs']} documents** ({n_chunks} chunks, "
            f"{n_entities} entities, {n_edges} entity edges; fingerprint "
            f"{data['corpus_fingerprint']}).",
            f"Queries: **{data['counts']['total']} total** — fixed stratified split "
            f"**{data['counts']['dev']} dev / {data['counts']['test']} held-out test**.",
            "Protocol: (w_temporal, w_relational) grid-searched on **dev only** "
            "(w_semantic=1.0); held-out **test** evaluated at the dev-selected weights and "
            "at the shipped defaults.",
            f"Recency is scored against the benchmark anchor date "
            f"{BENCHMARK_ANCHOR.date().isoformat()} (local midnight), not the run date.",
            "",
            f"Dev-selected weights: **w_semantic = 1.00, w_temporal = {wt_star:.2f}, "
            f"w_relational = {wr_star:.2f}** (dev MRR {best_dev['mrr']:.3f}, "
            f"dev R@1 {best_dev['recall@1']:.3f} vs semantic-only dev MRR "
            f"{dev_grid[0]['mrr']:.3f}, dev R@1 {dev_grid[0]['recall@1']:.3f}).",
            "",
            "## Held-Out Test Ablation (80 queries)",
            "",
            "| Configuration | Recall@1 | Recall@5 | Recall@10 | MRR | nDCG@10 |",
            "|---|---|---|---|---|---|",
            f"| Semantic-only (1.00 / 0.00 / 0.00) | {t_sem['recall@1']:.3f} | {t_sem['recall@5']:.3f} | {t_sem['recall@10']:.3f} | {t_sem['mrr']:.3f} | {t_sem['ndcg@10']:.3f} |",
            f"| + Temporal (1.00 / {wt_star:.2f} / 0.00) | {t_tmp['recall@1']:.3f} | {t_tmp['recall@5']:.3f} | {t_tmp['recall@10']:.3f} | {t_tmp['mrr']:.3f} | {t_tmp['ndcg@10']:.3f} |",
            f"| + Relational (1.00 / 0.00 / {wr_star:.2f}) | {t_rel['recall@1']:.3f} | {t_rel['recall@5']:.3f} | {t_rel['recall@10']:.3f} | {t_rel['mrr']:.3f} | {t_rel['ndcg@10']:.3f} |",
            f"| Shipped Defaults (1.00 / {live_cfg.fusion_weight_temporal:.2f} / {live_cfg.fusion_weight_relational:.2f}) | {t_ship['recall@1']:.3f} | {t_ship['recall@5']:.3f} | {t_ship['recall@10']:.3f} | {t_ship['mrr']:.3f} | {t_ship['ndcg@10']:.3f} |",
            f"| **Full Fusion (1.00 / {wt_star:.2f} / {wr_star:.2f})** | **{t_all['recall@1']:.3f}** | **{t_all['recall@5']:.3f}** | **{t_all['recall@10']:.3f}** | **{t_all['mrr']:.3f}** | **{t_all['ndcg@10']:.3f}** |",
            "",
            "## Shipped Defaults vs Semantic-Only — Paired Statistics (Held-Out Test, n=80)",
            "",
            "| Metric | Semantic-only | Shipped Defaults | Delta | 95% Bootstrap CI | Paired p-value | Wins / Losses / Ties |",
            "|---|---|---|---|---|---|---|",
        ]
        for k, label in (
            ("recall@1", "Recall@1"),
            ("recall@5", "Recall@5"),
            ("recall@10", "Recall@10"),
            ("mrr", "MRR"),
            ("ndcg@10", "nDCG@10"),
        ):
            st = stats_ship_vs_sem[k]
            lines.append(
                f"| {label} | {t_sem[k]:.3f} | {t_ship[k]:.3f} | "
                f"{st['delta']:+.3f} | [{st['ci95_lo']:+.3f}, {st['ci95_hi']:+.3f}] | "
                f"{st['p_value']:.4f} | {st['wins']} / {st['losses']} / {st['ties']} |"
            )

        lines += [
            "",
            "## Dev-Selected Full Fusion vs Semantic-Only — Paired Statistics (Held-Out Test, n=80)",
            "",
            "| Metric | Semantic-only | Full Fusion | Delta | 95% Bootstrap CI | Paired p-value | Wins / Losses / Ties |",
            "|---|---|---|---|---|---|---|",
        ]
        for k, label in (
            ("recall@1", "Recall@1"),
            ("recall@5", "Recall@5"),
            ("recall@10", "Recall@10"),
            ("mrr", "MRR"),
            ("ndcg@10", "nDCG@10"),
        ):
            st = stats_full_vs_sem[k]
            lines.append(
                f"| {label} | {t_sem[k]:.3f} | {t_all[k]:.3f} | "
                f"{st['delta']:+.3f} | [{st['ci95_lo']:+.3f}, {st['ci95_hi']:+.3f}] | "
                f"{st['p_value']:.4f} | {st['wins']} / {st['losses']} / {st['ties']} |"
            )

        lines += [
            "",
            "## Incremental Signal Uplifts on Held-Out Test (MRR & Recall@1)",
            "",
            f"- **Relational alone vs Semantic-only**: ΔMRR = {stats_rel_vs_sem['mrr']['delta']:+.3f} "
            f"[{stats_rel_vs_sem['mrr']['ci95_lo']:+.3f}, {stats_rel_vs_sem['mrr']['ci95_hi']:+.3f}] "
            f"(p={stats_rel_vs_sem['mrr']['p_value']:.4f}), "
            f"ΔR@1 = {stats_rel_vs_sem['recall@1']['delta']:+.3f} "
            f"(wins/losses={stats_rel_vs_sem['recall@1']['wins']}/{stats_rel_vs_sem['recall@1']['losses']})",
            f"- **Temporal alone vs Semantic-only**: ΔMRR = {stats_tmp_vs_sem['mrr']['delta']:+.3f} "
            f"[{stats_tmp_vs_sem['mrr']['ci95_lo']:+.3f}, {stats_tmp_vs_sem['mrr']['ci95_hi']:+.3f}] "
            f"(p={stats_tmp_vs_sem['mrr']['p_value']:.4f}), "
            f"ΔR@1 = {stats_tmp_vs_sem['recall@1']['delta']:+.3f} "
            f"(wins/losses={stats_tmp_vs_sem['recall@1']['wins']}/{stats_tmp_vs_sem['recall@1']['losses']})",
            f"- **Full Fusion vs Semantic+Temporal** (incremental relational uplift): "
            f"ΔMRR = {stats_full_vs_tmp['mrr']['delta']:+.3f} "
            f"[{stats_full_vs_tmp['mrr']['ci95_lo']:+.3f}, {stats_full_vs_tmp['mrr']['ci95_hi']:+.3f}] "
            f"(p={stats_full_vs_tmp['mrr']['p_value']:.4f}), "
            f"ΔR@1 = {stats_full_vs_tmp['recall@1']['delta']:+.3f} "
            f"(wins/losses={stats_full_vs_tmp['recall@1']['wins']}/{stats_full_vs_tmp['recall@1']['losses']})",
            "",
            f"## Held-Out Test Breakdown by Query Category: Shipped Defaults "
            f"(1.00 / {live_cfg.fusion_weight_temporal:.2f} / {live_cfg.fusion_weight_relational:.2f})",
            "",
            "| Category | n | R@1 (sem -> shipped) | R@10 (sem -> shipped) | MRR (sem -> shipped) | Δ MRR [95% CI] | p |",
            "|---|---|---|---|---|---|---|",
        ]
        for cat in categories:
            c = by_cat[cat]
            ms = c["shipped_mrr_stats"]
            lines.append(
                f"| {cat} | {c['n']} | "
                f"{c['semantic_only']['recall@1']:.3f} -> {c['shipped_defaults']['recall@1']:.3f} | "
                f"{c['semantic_only']['recall@10']:.3f} -> {c['shipped_defaults']['recall@10']:.3f} | "
                f"{c['semantic_only']['mrr']:.3f} -> {c['shipped_defaults']['mrr']:.3f} | "
                f"{ms['delta']:+.3f} [{ms['ci95_lo']:+.3f}, {ms['ci95_hi']:+.3f}] | {ms['p_value']:.4f} |"
            )
        lines += [
            "",
            f"## Held-Out Test Breakdown by Query Category: Dev-Selected Weights "
            f"(1.00 / {wt_star:.2f} / {wr_star:.2f})",
            "",
            "| Category | n | R@1 (sem -> fused) | R@10 (sem -> fused) | MRR (sem -> fused) | Δ MRR [95% CI] | p |",
            "|---|---|---|---|---|---|---|",
        ]
        for cat in categories:
            c = by_cat[cat]
            ms = c["mrr_stats"]
            lines.append(
                f"| {cat} | {c['n']} | "
                f"{c['semantic_only']['recall@1']:.3f} -> {c['fusion']['recall@1']:.3f} | "
                f"{c['semantic_only']['recall@10']:.3f} -> {c['fusion']['recall@10']:.3f} | "
                f"{c['semantic_only']['mrr']:.3f} -> {c['fusion']['mrr']:.3f} | "
                f"{ms['delta']:+.3f} [{ms['ci95_lo']:+.3f}, {ms['ci95_hi']:+.3f}] | {ms['p_value']:.4f} |"
            )

        RESULTS_DIR.mkdir(parents=True, exist_ok=True)
        (RESULTS_DIR / "fusion_REPORT.md").write_text("\n".join(lines) + "\n")
        (RESULTS_DIR / "fusion_results.json").write_text(json.dumps(results, indent=2) + "\n")
        print("\n".join(lines))
        return 0
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        timeutil.set_now_override(None)


if __name__ == "__main__":
    raise SystemExit(main())
