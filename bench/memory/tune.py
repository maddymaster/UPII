#!/usr/bin/env python3
"""Tune upii's similarity threshold on the dev conversations, with retrieval only.

No answerer, no judge and no paid call: only the upii backend's own retrieval (local
MiniLM embeddings) runs. The LoCoMo dev conversations (0, 1 and 2) are ingested through
the pinned harness's own ingest code, exactly as run.py does. Every question in the scored
categories is searched once per candidate threshold, and each context budget takes results
in rank order with run.py's own budget rule and memory-block rendering.

For every candidate and budget the log records:

- the evidence-hit rate: the share of questions where every evidence turn of the question
  appears in full in the memory block that fits the budget (whitespace normalised);
- the any-turn rate: the share where at least one evidence turn appears in full;
- the memory tokens of that block (mean, p50 and p95) and the memories it holds.

The tuned threshold is chosen with the pre-registered rule (SELECTION_RULE). A threshold
only removes results, so on its own the hit rate would always favour "no threshold"; the
rule therefore takes the highest threshold that costs at most one percentage point.

Writes bench/memory/results/<name>/tuning_log.json, per_question.json and TUNING.md.
Refuses to start on a dirty tree, like run.py, and refuses any test conversation.

    python bench/memory/tune.py --name tune-dev
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import platform
import re
import sys
import tempfile
import uuid
from datetime import datetime, timezone
from fractions import Fraction

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import fetch  # noqa: E402
import run as runner  # noqa: E402
from backends import make_backend  # noqa: E402

# Pre-registered (Maddy, 23 Dec 2026). None is "no threshold".
CANDIDATES = (None, 0.10, 0.15, 0.20, 0.25, 0.30, 0.35, 0.40)
TOLERANCE_POINTS = 1
SELECTION_BUDGET = runner.HEADLINE_BUDGET
SELECTION_RULE = (
    "On the dev conversations, at the headline budget (4,000 tokens), take the evidence-hit "
    "rate of 'no threshold'. Choose the highest candidate threshold whose evidence-hit rate is "
    "at most 1 percentage point below it. Ties go to fewer mean memory tokens.")
EVIDENCE_HIT = (
    "A question is a hit at a budget only when every one of its evidence turns appears in full "
    "(whitespace normalised) in the memory block that fits that budget. The any-turn rate, "
    "where at least one evidence turn appears in full, is reported beside it. An evidence turn's "
    "text is the text the harness gives every backend for that turn ('Speaker: text', with any "
    "image caption). Questions with no evidence, or with an evidence id that is not a turn of "
    "the conversation, are left out and listed.")

_WS = re.compile(r"\s+")
_DIA = re.compile(r"D\d+:\d+")


def norm(text: str) -> str:
    """Normalize whitespace in *text*: collapse runs to single space, strip ends."""
    return _WS.sub(" ", text or "").strip()


def label(threshold: float | None) -> str:
    """The human-readable label for a threshold candidate: ``'none'`` or ``'X.XX'``."""
    return "none" if threshold is None else f"{threshold:.2f}"


def evidence_ids(qa: dict) -> list[str]:
    """Dialogue ids in a question's evidence, in order, without repeats. Some LoCoMo
    entries hold several ids in one string; every id in it counts."""
    ids: list[str] = []
    for ref in qa.get("evidence") or []:
        ids += _DIA.findall(str(ref))
    return list(dict.fromkeys(ids))


def turn_texts(conversation: dict, L) -> dict[str, str]:
    """dia_id -> the turn's text exactly as the harness hands it to every backend."""
    a, b = conversation["speaker_a"], conversation["speaker_b"]
    out: dict[str, str] = {}
    for _key, _date, turns in L.get_sorted_sessions(conversation):
        for t in turns:
            did = t.get("dia_id")
            if not did:
                continue
            chunks = L.session_to_chunks([t], a, b)
            if chunks:
                out[did] = norm(chunks[0][0]["content"])
    return out


def score_question(formatted: list[dict], block, count, evidence: list[str],
                   budgets) -> dict[str, dict]:
    """Per budget: memories taken, memory tokens, and whether all / any evidence is in."""
    tokens_of = lambda k: count(block(formatted[:k]))
    out = {}
    for b in budgets:
        k = runner.select_within_budget(len(formatted), b, tokens_of)
        text = norm(block(formatted[:k])) if k else ""
        found = [e in text for e in evidence]
        out[str(b)] = {"memories": k, "memory_tokens": tokens_of(k) if k else 0,
                       "all": bool(found) and all(found), "any": any(found)}
    return out


def aggregate(records: list[dict], candidates, budgets) -> dict:
    """label -> budget -> counts, rates (%) and token statistics."""
    out: dict = {}
    n = len(records)
    for c in candidates:
        lab = label(c)
        out[lab] = {}
        for b in budgets:
            cells = [r["results"][lab][str(b)] for r in records]
            hits_all = sum(1 for x in cells if x["all"])
            hits_any = sum(1 for x in cells if x["any"])
            out[lab][str(b)] = {
                "questions": n, "hits_all": hits_all, "hits_any": hits_any,
                "evidence_hit_rate": round(100 * hits_all / n, 2) if n else None,
                "any_turn_rate": round(100 * hits_any / n, 2) if n else None,
                "memory_tokens": runner.percentiles(x["memory_tokens"] for x in cells),
                "memories": runner.percentiles(x["memories"] for x in cells),
            }
    return out


def select(agg: dict, candidates, budget: int = SELECTION_BUDGET,
           tolerance_points=TOLERANCE_POINTS) -> float | None:
    """The pre-registered choice. Rates are compared as exact fractions of the same
    questions, so rounding cannot move a candidate across the line."""
    base = agg["none"][str(budget)]
    n = base["questions"]
    if not n:
        raise ValueError("no questions with evidence: nothing to tune on")
    line = Fraction(base["hits_all"], n) - Fraction(tolerance_points, 100)
    eligible = [c for c in candidates if Fraction(agg[label(c)][str(budget)]["hits_all"], n) >= line]

    def key(c):
        mean = (agg[label(c)][str(budget)]["memory_tokens"] or {}).get("mean") or 0
        return (-(c if c is not None else -1.0), mean)
    return sorted(eligible, key=key)[0]


def write_outputs(out_dir: str, log: dict, records: list[dict]) -> str:
    """Write tuning_log.json, per_question.json and TUNING.md to *out_dir*; return the MD path."""
    with open(os.path.join(out_dir, "tuning_log.json"), "w", encoding="utf-8") as f:
        json.dump(log, f, indent=2, sort_keys=True)
        f.write("\n")
    with open(os.path.join(out_dir, "per_question.json"), "w", encoding="utf-8") as f:
        json.dump(records, f, indent=1, sort_keys=True)
        f.write("\n")
    lines = [
        f"# upii threshold tuning: {log['name']}",
        "",
        "LoCoMo is licensed CC BY-NC 4.0 (non-commercial use; see METHOD.md, Licences).",
        "",
        f"Generated by `{log['command']}`.",
        "",
        "Split: dev conversations "
        f"({', '.join(map(str, log['conversations']))}) only. Retrieval only: no answerer, "
        "no judge, no paid call.",
        "",
        f"- Selection rule: {log['selection_rule']}",
        f"- Evidence hit: {log['evidence_hit']}",
        f"- Candidates: {', '.join(log['candidates'])}",
        f"- Questions scored: {log['questions']} (categories {log['categories']}); "
        f"left out: {len(log['excluded'])}",
        f"- **Chosen threshold: {log['chosen']['label']}**",
        "",
    ]
    for b in log["budgets"]:
        lines += [f"## Budget {b} tokens" + (" (headline, used for the choice)"
                                              if b == log["selection_budget"] else ""), "",
                  "| Threshold | Evidence-hit rate (%) | Any-turn rate (%) | Memory tokens mean | p50 | p95 | Memories mean |",
                  "|---|---|---|---|---|---|---|"]
        for lab in log["candidates"]:
            r = log["results"][lab][str(b)]
            t = r["memory_tokens"] or {}
            m = r["memories"] or {}
            lines.append(f"| {lab} | {r['evidence_hit_rate']} | {r['any_turn_rate']} | "
                         f"{t.get('mean')} | {t.get('p50')} | {t.get('p95')} | {m.get('mean')} |")
        lines.append("")
    lines += [
        "## Settings",
        "",
        f"- Top-k {log['top_k']}; budgets {log['budgets']} ({log['tokenizer']})",
        f"- Harness `{log['harness_commit']}`; dataset sha256 `{log['dataset_sha256']}`",
        f"- upii commit `{log['upii_commit']}`{' (with local changes)' if log['upii_dirty'] else ''}",
        f"- Python {log['python']}, {log['platform']}",
        f"- Started {log['started']}, finished {log['finished']}",
        "",
    ]
    if log["excluded"]:
        lines += ["## Left out", ""]
        lines += [f"- conversation {e['conversation']} question {e['question']}: {e['reason']}"
                  for e in log["excluded"]]
        lines.append("")
    path = os.path.join(out_dir, "TUNING.md")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    return path


async def tune(args) -> dict:
    """Tune upii's similarity threshold on dev conversations and return the tuning log."""
    runner.require_clean_tree()
    lock = fetch.load_lock()
    if fetch.harness_commit(fetch.HARNESS_DIR) != lock["harness"]["commit"]:
        raise SystemExit("pinned harness not fetched; run: python bench/memory/fetch.py")
    if fetch.HARNESS_DIR not in sys.path:
        sys.path.insert(0, fetch.HARNESS_DIR)
    dataset_path = fetch.verify_dataset("locomo", lock)

    out_dir = os.path.join(HERE, "results", args.name)
    if os.path.exists(os.path.join(out_dir, "tuning_log.json")):
        raise SystemExit(f"{out_dir} already has a tuning log; pick another --name")
    os.makedirs(out_dir, exist_ok=True)

    from benchmarks.common.mem0_client import format_search_results
    from benchmarks.common.utils import GracefulShutdown
    from benchmarks.locomo import prompts as P
    from benchmarks.locomo import run as L

    P.ANSWERER_MEMORY_LIMIT = runner.UNLIMITED  # as run.py: budgets, not the 200-memory cap
    dataset = L.load_dataset(dataset_path)
    categories = [int(c) for c in args.categories.split(",")]
    count = runner.token_counter()
    budgets = list(runner.TOKEN_BUDGETS)
    started = datetime.now(timezone.utc)
    run_id = uuid.uuid4().hex[:8]
    records: list[dict] = []
    excluded: list[dict] = []
    backend = make_backend("upii")
    shutdown = GracefulShutdown()
    with shutdown:
        async with backend:
            for ci in args.conversation_list:
                entry = dataset[ci]
                ok, user_id, _ = await L.ingest_conversation(ci, entry, backend, runner.LOG, run_id,
                                                             args.name, tempfile.mkdtemp(), shutdown,
                                                             debug=False)
                if not ok:
                    raise SystemExit(f"ingest failed for conversation {ci}")
                runner.prepare_store(backend, user_id)
                texts = turn_texts(entry["conversation"], L)
                sessions = L.get_sorted_sessions(entry["conversation"])
                ref_date = sessions[-1][1] if sessions else None
                qs = [(qi, qa) for qi, qa in enumerate(entry.get("qa", []))
                      if qa.get("category") in categories]
                if args.max_questions is not None:
                    qs = qs[: args.max_questions]
                for qi, qa in qs:
                    if shutdown.requested:
                        raise SystemExit("stopped before the tuning finished; nothing was chosen")
                    ids = evidence_ids(qa)
                    unknown = [i for i in ids if i not in texts]
                    if not ids or unknown:
                        excluded.append({"conversation": ci, "question": qi,
                                         "reason": "no evidence ids" if not ids
                                         else f"evidence id not a turn: {', '.join(unknown)}"})
                        continue
                    block = runner.locomo_block_fn(qa["question"], ref_date)
                    evidence = [texts[i] for i in ids]
                    res = {}
                    for c in CANDIDATES:
                        backend.min_similarity = c
                        raw = await backend.search(qa["question"], user_id, top_k=args.top_k)
                        formatted, _ = format_search_results(raw)
                        res[label(c)] = score_question(formatted, block, count, evidence, budgets)
                    backend.min_similarity = None
                    records.append({"conversation": ci, "question": qi,
                                    "category": qa.get("category"), "evidence": ids, "results": res})
                await backend.delete_user(user_id)

    agg = aggregate(records, CANDIDATES, budgets)
    chosen = select(agg, CANDIDATES)
    log = {
        "name": args.name, "purpose": "upii similarity threshold tuning (pre-registered, T-093)",
        "command": "python bench/memory/tune.py " + " ".join(args.argv),
        "split": "dev", "conversations": args.conversation_list, "categories": args.categories,
        "questions": len(records), "excluded": excluded,
        "candidates": [label(c) for c in CANDIDATES], "budgets": budgets,
        "headline_budget": runner.HEADLINE_BUDGET, "selection_budget": SELECTION_BUDGET,
        "tokenizer": runner.TOKENIZER, "top_k": args.top_k,
        "selection_metric": "evidence-hit rate (every evidence turn in full) at the headline budget",
        "selection_rule": SELECTION_RULE, "tolerance_points": TOLERANCE_POINTS,
        "evidence_hit": EVIDENCE_HIT,
        "results": agg,
        "chosen": {"threshold": chosen, "label": label(chosen)},
        "answerer": None, "judge": None, "paid_calls": 0,
        "harness_commit": lock["harness"]["commit"],
        "dataset_sha256": lock["datasets"]["locomo"]["sha256"],
        "upii_commit": runner.git_commit(runner.REPO), "upii_dirty": runner.git_dirty(runner.REPO),
        "python": platform.python_version(), "platform": platform.platform(),
        "packages": runner.package_versions(),
        "started": started.isoformat(timespec="seconds"),
        "finished": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    print(f"report: {write_outputs(out_dir, log, records)}")
    print(f"chosen threshold: {label(chosen)}")
    return log


def parse_args(argv=None):
    """Parse CLI arguments for threshold tuning; return an argparse.Namespace."""
    argv = list(sys.argv[1:] if argv is None else argv)
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--name", required=True, help="results folder name under bench/memory/results/")
    ap.add_argument("--conversations", default=",".join(map(str, runner.DEV_CONVERSATIONS)),
                    help="dev conversations only (default 0,1,2)")
    ap.add_argument("--categories", default="1,2,3,4", help="LoCoMo categories, as run.py")
    ap.add_argument("--max-questions", type=int, default=None,
                    help="per conversation; for a smoke test only, not for the pre-registered tuning")
    ap.add_argument("--top-k", type=int, default=200, help="results searched per question, as run.py")
    args = ap.parse_args(argv)
    args.argv = argv
    args.conversation_list = [int(c) for c in args.conversations.split(",") if c.strip()]
    if runner.split_of(args.conversation_list) != "dev":
        ap.error("tuning uses the dev conversations (0-2) only; the test conversations (3-9) "
                 "are never seen before the scored runs")
    return args


def main(argv=None) -> int:
    """CLI entry point: tune the threshold and return 0."""
    asyncio.run(tune(parse_args(argv)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
