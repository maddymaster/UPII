#!/usr/bin/env python3
"""Write the result tables from finished runs, and refuse when any cell is missing.

Reads each run folder that run.py wrote (summary.json, raw/*.json, REPORT.md) and, for
LoCoMo, the paper-judge re-grade of every cell (regrade.py --cutoff <cell>). Writes one
Markdown file with:

- every configuration and every cell: full history and no context (both unbudgeted),
  plain vector, Mem0 at every context budget plus its original-cutoff cell, and
  the upii rows "no threshold", "shipped (0.20)" (headline budget only) and "tuned";
- overall accuracy with a bootstrap 95% interval over questions, prompt tokens per
  answer, retrieval time (p50 and p95) and a link to each run's report;
- accuracy in every scored category, with both judges for LoCoMo.

If any configuration, cell, category, judge or figure is missing, nothing is written:
the missing items are listed and the exit code is 2. A table with a gap is not a table.

LoCoMo tables are written for one side of the pre-registered split: every run must be a
test run (conversations 3-9), or every run a dev run (0-2), or every run part of one
pre-flight slice. The table says which. The tuned upii row is refused in a dev table: its
threshold was chosen on the dev conversations, so it is reported on test only.

    python bench/memory/tables.py --benchmark locomo --out bench/memory/results/tables-locomo.md \\
        bench/memory/results/locomo-full bench/memory/results/locomo-none ...
    python bench/memory/tables.py --benchmark locomo --out tables.md --from bench/memory/results/preflight
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import random
import sys

CONFIG_ORDER = ["full_history", "no_context", "vector", "mem0_oss",
                "upii: no threshold", "upii: shipped (0.20)", "upii: tuned"]
CATEGORY_KEY = {"locomo": "by_category", "longmemeval": "by_question_type"}
TUNED = "upii: tuned"
SPLIT_TITLES = {"test": "test conversations (3-9)",
                "dev": "dev conversations (0-2): development set, not a test result",
                "pre-flight": "pre-flight slice on dev conversations: a cost check, not reported"}


def expected_cells(budgets, headline, mem0_cutoff) -> dict[str, list[str]]:
    """Map each configuration name to the list of cell labels it must contribute."""
    b = [f"budget_{n}" for n in budgets]
    return {
        "full_history": ["all"],
        "no_context": ["no_context"],
        "vector": b,
        "mem0_oss": b + ([f"original_top_{mem0_cutoff}"] if mem0_cutoff else ["original_top_<not set>"]),
        "upii: no threshold": b,
        "upii: shipped (0.20)": [f"budget_{headline}"],
        "upii: tuned": b,
    }


def bootstrap_interval(scores, resamples: int = 1000, seed: int = 0) -> tuple[float, float]:
    """95% percentile interval of accuracy (in %) over questions, resampled with replacement."""
    rng = random.Random(seed)
    n = len(scores)
    means = sorted(sum(scores[rng.randrange(n)] for _ in range(n)) / n * 100 for _ in range(resamples))
    return round(means[int(0.025 * (resamples - 1))], 1), round(means[int(0.975 * (resamples - 1))], 1)


def _load(path: str):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _raw_cells(run_dir: str, cell: str) -> list[dict] | None:
    files = sorted(glob.glob(os.path.join(run_dir, "raw", "*.json")))
    out = []
    for p in files:
        c = (_load(p).get("cutoff_results") or {}).get(cell)
        if c is None:
            return None
        out.append(c)
    return out or None


def run_split(benchmark: str, runs: dict, missing: list[str]) -> str | None:
    """The one split every run belongs to (LoCoMo), or None (LongMemEval)."""
    if benchmark != "locomo":
        return None
    splits = {}
    for conf, (d, s) in runs.items():
        sp = s.get("split")
        if sp not in SPLIT_TITLES:
            missing.append(f"{d}: no dev/test split recorded (a run from before the "
                           "pre-registration, or a run over both sides)")
        splits.setdefault(sp, []).append(conf)
    if len(splits) > 1:
        missing.append("runs come from different sides of the split: "
                       + "; ".join(f"{sp}: {', '.join(c)}" for sp, c in sorted(splits.items(), key=str)))
        return None
    split = next(iter(splits), None)
    if split == "dev" and TUNED in runs:
        missing.append(f"{TUNED}: the tuned row is reported on test conversations only "
                       "(its threshold was chosen on dev)")
    return split


def collect(benchmark: str, run_dirs: list[str], judge_model: str, resamples: int, seed: int):
    """(rows, categories, missing, split): one row per configuration and cell."""
    missing: list[str] = []
    runs: dict[str, tuple[str, dict]] = {}
    for d in run_dirs:
        sp = os.path.join(d, "summary.json")
        if not os.path.exists(sp):
            missing.append(f"{d}: no summary.json (run not finished)")
            continue
        s = _load(sp)
        if s.get("benchmark") != benchmark:
            missing.append(f"{d}: benchmark {s.get('benchmark')}, expected {benchmark}")
            continue
        conf = s.get("configuration")
        if conf in runs:
            missing.append(f"{conf}: two runs given ({runs[conf][0]} and {d}); give one")
            continue
        runs[conf] = (d, s)
    split = run_split(benchmark, runs, missing)

    budgets = {tuple(s.get("budgets") or ()) for _, s in runs.values()}
    headlines = {s.get("headline_budget") for _, s in runs.values()}
    if len(budgets) > 1 or len(headlines) > 1:
        missing.append("runs disagree on the context budgets or the headline budget")
    budgets_l = list(next(iter(budgets))) if budgets else []
    headline = next(iter(headlines)) if headlines else None
    mem0_cutoff = runs.get("mem0_oss", (None, {}))[1].get("mem0_original_cutoff")
    expected = expected_cells(budgets_l, headline, mem0_cutoff)

    cat_key = CATEGORY_KEY[benchmark]
    categories = sorted({c for _, s in runs.values() for m in (s.get("metrics") or {}).values()
                         for c in (m.get(cat_key) or {})})
    rows = []
    for conf in CONFIG_ORDER:
        if conf not in runs:
            missing.append(f"{conf}: no run")
            continue
        d, s = runs[conf]
        lat = (s.get("latency") or {}).get("retrieval_ms") or {}
        for cell in expected[conf]:
            where = f"{conf} / {cell}"
            m = (s.get("metrics") or {}).get(cell)
            if cell not in (s.get("cells") or []) or not m:
                missing.append(f"{where}: cell not in the run")
                continue
            row = {"configuration": conf, "cell": cell, "report": os.path.join(d, "REPORT.md"),
                   "accuracy": (m.get("overall") or {}).get("accuracy"),
                   "categories": {c: ((m.get(cat_key) or {}).get(c) or {}).get("accuracy")
                                  for c in categories},
                   "retrieval_p50": lat.get("p50"), "retrieval_p95": lat.get("p95")}
            raw = _raw_cells(d, cell)
            if raw is None:
                missing.append(f"{where}: saved answers missing in raw/")
            else:
                tok = [c.get("answer_prompt_tokens") for c in raw]
                row["tokens"] = None if any(t is None for t in tok) else round(sum(tok) / len(tok), 1)
                row["interval"] = bootstrap_interval([float(c.get("score", 0.0)) for c in raw],
                                                     resamples, seed)
            if benchmark == "locomo":
                rp = os.path.join(d, f"regrade-mem0-paper-{judge_model.replace(':', '_')}-{cell}",
                                  "summary.json")
                if os.path.exists(rp):
                    rg = _load(rp).get("regrade") or {}
                    row["paper"] = (rg.get("overall") or {}).get("accuracy")
                    row["paper_categories"] = {c: ((rg.get("by_category") or {}).get(c) or {}).get("accuracy")
                                               for c in categories}
                else:
                    missing.append(f"{where}: no paper-judge re-grade (regrade.py --cutoff {cell})")
                    row["paper"], row["paper_categories"] = None, {}
            for key in ("accuracy", "tokens", "interval", "retrieval_p50", "retrieval_p95"):
                if row.get(key) is None:
                    missing.append(f"{where}: {key.replace('_', ' ')} not recorded")
            for c, v in row["categories"].items():
                if v is None:
                    missing.append(f"{where}: category {c} missing")
            if benchmark == "locomo" and row.get("paper") is not None:
                if any(row["paper_categories"].get(c) is None for c in categories):
                    missing.append(f"{where}: paper judge has no score for every category")
            rows.append(row)
    if not categories:
        missing.append("no scored categories in any run")
    return rows, categories, missing, split


def _f(v) -> str:
    return f"{v:.1f}" if isinstance(v, (int, float)) else str(v)


def render(benchmark: str, rows: list[dict], categories: list[str], out_path: str,
           judge_model: str, resamples: int, seed: int, split: str | None = None) -> str:
    """Write one Markdown file with an Overall and By-category table for every row."""
    base = os.path.dirname(os.path.abspath(out_path))
    locomo = benchmark == "locomo"
    lines = [f"# Memory benchmark tables: {benchmark}", ""]
    if split:
        lines += [f"Split: {SPLIT_TITLES[split]}.", ""]
    lines += [
             "Accuracy in %. Interval: bootstrap 95% over questions "
             f"({resamples} resamples, seed {seed}), harness judge. Tokens: prompt tokens per "
             "answer as the answering model reported them. Retrieval: milliseconds per question, "
             "store built before timing." + (f" Paper judge: the paper's prompt with {judge_model}."
                                              if locomo else ""), "",
             "## Overall", ""]
    head = ["Configuration", "Cell", "harness judge", "95% interval"]
    head += ["paper judge"] if locomo else []
    head += ["Tokens per answer", "Retrieval p50 (ms)", "Retrieval p95 (ms)", "Report"]
    lines += ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    for r in rows:
        cells = [r["configuration"], r["cell"], _f(r["accuracy"]),
                 f"[{_f(r['interval'][0])}, {_f(r['interval'][1])}]"]
        cells += [_f(r["paper"])] if locomo else []
        link = os.path.relpath(os.path.abspath(r["report"]), base)
        cells += [_f(r["tokens"]), _f(r["retrieval_p50"]), _f(r["retrieval_p95"]), f"[REPORT.md]({link})"]
        lines.append("| " + " | ".join(cells) + " |")
    judges = [("harness judge", "categories")] + ([("paper judge", "paper_categories")] if locomo else [])
    for title, key in judges:
        lines += ["", f"## By category ({title})", "",
                  "| Configuration | Cell | " + " | ".join(categories) + " |",
                  "|---|---|" + "---|" * len(categories)]
        for r in rows:
            lines.append(f"| {r['configuration']} | {r['cell']} | "
                         + " | ".join(_f(r[key][c]) for c in categories) + " |")
    return "\n".join(lines) + "\n"


def main(argv=None) -> int:
    """CLI entry point: collect runs, verify completeness, write Markdown tables."""
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("runs", nargs="*", help="run folders (bench/memory/results/<name>)")
    ap.add_argument("--from", dest="from_dir", default=None,
                    help="take every run folder directly under this folder (e.g. a slice)")
    ap.add_argument("--benchmark", choices=sorted(CATEGORY_KEY), required=True)
    ap.add_argument("--out", required=True, help="Markdown file to write")
    ap.add_argument("--paper-judge-model", default="gpt-4o-mini")
    ap.add_argument("--bootstrap", type=int, default=1000, help="resamples for the intervals")
    ap.add_argument("--seed", type=int, default=0)
    args = ap.parse_args(argv)
    run_dirs = list(args.runs)
    if args.from_dir:
        run_dirs += sorted(os.path.dirname(p) for p in glob.glob(os.path.join(args.from_dir, "*", "summary.json")))
    if not run_dirs:
        ap.error("give run folders, or --from a folder that holds them")
    rows, categories, missing, split = collect(args.benchmark, run_dirs, args.paper_judge_model,
                                               args.bootstrap, args.seed)
    if missing:
        print("refusing to write the tables; missing:", file=sys.stderr)
        for m in missing:
            print(f"  - {m}", file=sys.stderr)
        return 2
    text = render(args.benchmark, rows, categories, args.out, args.paper_judge_model,
                  args.bootstrap, args.seed, split)
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        f.write(text)
    print(f"wrote {args.out}: {len(rows)} rows")
    return 0


if __name__ == "__main__":
    sys.exit(main())
