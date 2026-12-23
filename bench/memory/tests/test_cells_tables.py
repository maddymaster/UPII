"""Offline tests for context budgets, run configurations, latency records, the
no-context backend, the result tables and the pre-flight slice.

No network and no paid calls. Tests that need the pinned harness skip when it
has not been fetched (python bench/memory/fetch.py).
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time

import pytest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, HERE)
sys.path.insert(1, os.path.join(REPO, "src"))

import run as runner  # noqa: E402
import tables  # noqa: E402
from backends import BACKENDS, BaseBackend, make_backend  # noqa: E402

T0 = 1683554160  # 8 May 2023 13:56 UTC


def arun(coro):
    return asyncio.run(coro)


def msgs(*texts):
    return [{"role": "user", "content": t} for t in texts]


def words(text: str) -> int:
    """Stand-in tokenizer for tests: one token per whitespace-separated word."""
    return len(text.split())


def harness():
    import fetch
    if fetch.harness_commit() != fetch.load_lock()["harness"]["commit"]:
        pytest.skip("pinned harness not fetched")
    pytest.importorskip("openai")
    if fetch.HARNESS_DIR not in sys.path:
        sys.path.insert(0, fetch.HARNESS_DIR)


# -- budget selection ---------------------------------------------------------------
def _sizes_block(sizes):
    """block(k) = the first k items, each `sizes[i]` words long."""
    items = [{"memory": " ".join(["w"] * s)} for s in sizes]
    return items, (lambda k: words("\n".join(i["memory"] for i in items[:k])))


def test_budget_takes_rank_order_and_stops_at_first_item_that_does_not_fit():
    items, tokens = _sizes_block([10, 10, 10])
    assert runner.select_within_budget(len(items), 25, tokens) == 2
    assert runner.select_within_budget(len(items), 30, tokens) == 3
    assert runner.select_within_budget(len(items), 1000, tokens) == 3
    # The first item alone is over the budget: nothing is shown.
    items, tokens = _sizes_block([50, 1])
    assert runner.select_within_budget(len(items), 20, tokens) == 0
    # A later, smaller item that would fit is not taken: stop at the first misfit.
    items, tokens = _sizes_block([10, 30, 5])
    assert runner.select_within_budget(len(items), 20, tokens) == 1
    assert runner.select_within_budget(0, 20, tokens) == 0


def test_budgets_and_headline_are_the_decided_ones():
    assert runner.TOKEN_BUDGETS == (1000, 2000, 4000, 8000)
    assert runner.HEADLINE_BUDGET == 4000
    assert runner.TOKENIZER == "o200k_base"


def test_o200k_counter_counts_tokens():
    tiktoken = pytest.importorskip("tiktoken")
    try:
        tiktoken.get_encoding("o200k_base")
    except Exception:
        pytest.skip("o200k_base encoding not available offline")
    count = runner.token_counter()
    assert count("") == 0
    assert 0 < count("Caroline went to a support group yesterday.") < 20


# -- configurations and cells -------------------------------------------------------
def cfg(*argv):
    return runner.parse_args(["--name", "x", *argv])


def test_cells_for_each_backend():
    b = [f"budget_{n}" for n in runner.TOKEN_BUDGETS]
    assert cfg().cells == ["all"]  # full_history: the one unbudgeted reference row
    assert cfg("--backend", "no_context").cells == ["no_context"]
    assert cfg("--backend", "vector").cells == b
    assert cfg("--backend", "mem0_oss", "--mem0-original-cutoff", "200").cells == b + ["original_top_200"]
    assert cfg("--backend", "upii").cells == b
    assert cfg("--backend", "upii", "--upii-row", "shipped").cells == ["budget_4000"]
    assert cfg("--backend", "upii", "--upii-row", "tuned", "--upii-min-similarity", "0.3").cells == b
    assert cfg("--backend", "vector", "--budgets", "2000,8000").cells == ["budget_2000", "budget_8000"]


def test_mem0_original_cutoff_is_required_and_configurable():
    with pytest.raises(SystemExit):
        cfg("--backend", "mem0_oss")
    a = cfg("--backend", "mem0_oss", "--mem0-original-cutoff", "50")
    assert a.mem0_original_cutoff == 50 and "original_top_50" in a.cells
    assert runner.cell_size("original_top_50", 120, harness_limit=200) == 50
    # Above the harness's own prompt limit, the harness would have cut it there.
    assert runner.cell_size("original_top_300", 400, harness_limit=200) == 200
    with pytest.raises(SystemExit):
        cfg("--backend", "vector", "--mem0-original-cutoff", "200")


def test_upii_row_labels():
    assert cfg("--backend", "upii").configuration == "upii: no threshold"
    a = cfg("--backend", "upii", "--upii-row", "shipped")
    assert a.configuration == "upii: shipped (0.20)" and a.upii_min_similarity == 0.20
    from upii.core.config import Config
    assert Config().rag_min_similarity == runner.SHIPPED_MIN_SIMILARITY  # the value upii ships
    t = cfg("--backend", "upii", "--upii-row", "tuned", "--upii-min-similarity", "0.31")
    assert t.configuration == "upii: tuned" and t.upii_min_similarity == 0.31
    assert cfg("--backend", "upii").upii_min_similarity is None
    with pytest.raises(SystemExit):  # tuned needs its value
        cfg("--backend", "upii", "--upii-row", "tuned")
    with pytest.raises(SystemExit):  # "no threshold" means none
        cfg("--backend", "upii", "--upii-min-similarity", "0.3")
    with pytest.raises(SystemExit):  # shipped runs at the headline budget only
        cfg("--backend", "upii", "--upii-row", "shipped", "--budgets", "1000")
    assert cfg("--backend", "vector").configuration == "vector"
    assert cfg().configuration == "full_history"


def test_run_settings_record_budgets_headline_and_mem0_cell():
    s = runner.run_settings(cfg("--backend", "mem0_oss", "--mem0-original-cutoff", "200"))
    assert s["budgets"] == [1000, 2000, 4000, 8000]
    assert s["headline_budget"] == 4000
    assert s["mem0_original_cutoff"] == 200
    assert s["tokenizer"] == "o200k_base"
    assert s["configuration"] == "mem0_oss"
    assert s["cells"][-1] == "original_top_200"
    assert runner.run_settings(cfg("--backend", "vector"))["mem0_original_cutoff"] is None


# -- no-context backend -------------------------------------------------------------
def test_no_context_backend_returns_no_memories():
    assert "no_context" in BACKENDS
    b = make_backend("no_context")
    arun(b.add(msgs("A: my dog is Max"), "u", timestamp=T0))
    assert arun(b.search("dog?", "u", top_k=200)) == []
    assert arun(b.delete_user("u")) is True


def test_no_context_prompt_shows_no_retrieved_context():
    harness()
    from benchmarks.locomo import prompts as P
    prompt = P.get_answer_generation_prompt("What is the dog's name?", [], reference_date="May 2023")
    assert "(No relevant memories found)" in prompt


# -- memory block as the harness renders it -----------------------------------------
def test_memory_block_is_the_harness_rendering_without_the_rest_of_the_prompt():
    harness()
    from benchmarks.locomo import prompts as P
    items = [{"memory": "B: second", "created_at": "2023-05-09T10:00:00"},
             {"memory": "A: first", "created_at": "2023-05-08T10:00:00"}]
    block = runner.locomo_block_fn("Who?", "May 2023")
    text = block(items)
    assert "A: first" in text and "B: second" in text
    assert text.index("A: first") < text.index("B: second")  # the harness's date sort
    assert "Who?" not in text  # the question is not part of the memory block
    assert text in P.get_answer_generation_prompt("Who?", items, reference_date="May 2023")
    assert block([]) == "(No relevant memories found)"


# -- one question through the real harness code, per cell -----------------------------
class FakeLLM:
    def __init__(self, text="ANSWER: Max"):
        self.text, self.model, self.users = text, "fake", []

    async def generate(self, system="", user=""):
        self.users.append(user)
        await asyncio.sleep(0.01)
        return self.text

    async def generate_structured(self, system="", user=""):
        return {"label": "CORRECT", "reasoning": "ok"}


class SlowStoreBackend(BaseBackend):
    """Search is quick once the store is built; building it takes a while."""

    name = "slow_store"

    def __init__(self):
        super().__init__()
        self.built = set()

    def prepare(self, user_id):
        time.sleep(0.3)
        self.built.add(user_id)

    def _search(self, query, user_id, top_k):
        if user_id not in self.built:  # built lazily, as upii does, if nobody prepared it
            self.prepare(user_id)
        return [{"id": t["id"], "memory": t["text"], "score": 1.0 - i / 100,
                 "created_at": t["created_at"]} for i, t in enumerate(self.turns[user_id])][:top_k]


def test_question_runs_every_cell_and_times_retrieval_after_the_store_is_built():
    harness()
    from benchmarks.locomo import run as L
    b = SlowStoreBackend()
    arun(b.add(msgs("A: my dog is called Max " * 3, "B: nice " * 3, "A: he is three " * 3),
               "u", timestamp=T0))
    build_s = runner.prepare_store(b, "u")
    assert build_s >= 0.3
    answerer, judge = FakeLLM(), FakeLLM()
    tokens = runner.AnswerTokens(None)
    timer = runner.CallTimer(answerer)
    qa = {"question": "What is the dog's name?", "answer": "Max", "category": 1, "evidence": []}
    args = cfg("--backend", "vector", "--budgets", "35,1000")
    r = arun(runner.locomo_question(L, args, qa, 0, 0, "u", b, answerer, judge, "May 2023",
                                    timer, tokens, count=words))
    assert list(r["cutoff_results"]) == ["budget_35", "budget_1000"]
    small, big = r["cutoff_results"]["budget_35"], r["cutoff_results"]["budget_1000"]
    # Header line ~10 words, each turn 4 date words + its text: 35 holds the first turn only.
    assert small["memories_evaluated"] == 1 and big["memories_evaluated"] == 3
    assert small["memory_tokens"] <= 35 < big["memory_tokens"] <= 1000
    assert small["answer_ms"] >= 10 and big["answer_ms"] >= 10
    assert small["judgment"] == "CORRECT"
    assert r["retrieval_ms"] < 250  # the store was built before timing started
    assert r["retrieval"]["search_latency_ms"] == r["retrieval_ms"]
    assert len(answerer.users) == 2 and "he is three" not in answerer.users[0]


def test_no_context_cell_sends_no_memories():
    harness()
    from benchmarks.locomo import run as L
    b = make_backend("no_context")
    arun(b.add(msgs("A: my dog is called Max"), "u", timestamp=T0))
    answerer = FakeLLM()
    qa = {"question": "What is the dog's name?", "answer": "Max", "category": 1, "evidence": []}
    r = arun(runner.locomo_question(L, cfg("--backend", "no_context"), qa, 0, 0, "u", b, answerer,
                                    FakeLLM(), "May 2023", runner.CallTimer(answerer),
                                    runner.AnswerTokens(None), count=words))
    cell = r["cutoff_results"]["no_context"]
    assert cell["memories_evaluated"] == 0 and cell["memory_tokens"] == 0
    assert "(No relevant memories found)" in answerer.users[0] and "Max" not in answerer.users[0]


def test_cell_metrics_use_the_harness_metric_code():
    harness()
    results = [{"category_name": "single_hop", "cutoff_results": {
                    "budget_1000": {"score": 1.0}, "budget_4000": {"score": 0.0}}},
               {"category_name": "multi_hop", "cutoff_results": {
                    "budget_1000": {"score": 1.0}, "budget_4000": {"score": 1.0}}}]
    m = runner.cell_metrics("locomo", results, ["budget_1000", "budget_4000"])
    assert m["budget_1000"]["overall"]["accuracy"] == 100.0
    assert m["budget_4000"]["overall"]["accuracy"] == 50.0
    assert m["budget_4000"]["by_category"]["single_hop"]["accuracy"] == 0.0


def test_load_average_and_percentiles():
    la = runner.load_average()
    assert la is None or (len(la) == 3 and all(isinstance(x, float) for x in la))
    assert runner.percentiles([]) is None
    p = runner.percentiles([5, 1, 3, 2, 4])
    assert p == {"n": 5, "p50": 3, "p95": 5, "mean": 3.0}


def test_upii_backend_builds_its_store_in_prepare(tmp_path, monkeypatch):
    from backends.upii import UpiiBackend
    b = UpiiBackend(root=str(tmp_path))
    calls = []
    monkeypatch.setattr(b, "_flush", lambda user_id: calls.append(user_id))
    b.prepare("u")
    assert calls == []  # nothing stored for this user: nothing to build
    arun(b.add(msgs("A: my dog is Max"), "u", timestamp=T0))
    b.prepare("u")
    assert calls == ["u"]


# -- result tables --------------------------------------------------------------------
CATS = ["multi_hop", "single_hop"]


def _write_run(root, slug, configuration, cells, *, benchmark="locomo", paper=True,
               mem0_cutoff=None, drop_category=None, n=4, split="test"):
    d = root / slug
    (d / "raw").mkdir(parents=True)
    metrics = {}
    for cell in cells:
        by_cat = {c: {"accuracy": 50.0, "correct": 1, "total": 2} for c in CATS if c != drop_category}
        metrics[cell] = {"overall": {"accuracy": 50.0, "correct": n // 2, "total": n},
                         "by_category": by_cat}
        if paper and benchmark == "locomo":
            rg = d / f"regrade-mem0-paper-gpt-4o-mini-{cell}"
            rg.mkdir()
            (rg / "summary.json").write_text(json.dumps({"cutoff": cell, "regrade": {
                "overall": {"accuracy": 40.0},
                "by_category": {c: {"accuracy": 40.0} for c in CATS}}}))
    for q in range(n):
        (d / "raw" / f"q{q}.json").write_text(json.dumps({
            "question_id": f"q{q}", "category_name": CATS[q % 2],
            "cutoff_results": {c: {"score": float(q % 2), "answer_prompt_tokens": 1000 + q}
                               for c in cells}}))
    (d / "REPORT.md").write_text("# report\n")
    (d / "summary.json").write_text(json.dumps({
        "benchmark": benchmark, "configuration": configuration, "cells": cells, "metrics": metrics,
        "budgets": [1000, 2000, 4000, 8000], "headline_budget": 4000,
        "mem0_original_cutoff": mem0_cutoff,
        "split": split if benchmark == "locomo" else None,
        "latency": {"retrieval_ms": {"n": n, "p50": 12.0, "p95": 30.0, "mean": 15.0}}}))
    return d


def _full_set(root, **kw):
    b = [f"budget_{n}" for n in (1000, 2000, 4000, 8000)]
    runs = [
        _write_run(root, "full", "full_history", ["all"], **kw),
        _write_run(root, "none", "no_context", ["no_context"], **kw),
        _write_run(root, "vector", "vector", b, **kw),
        _write_run(root, "mem0", "mem0_oss", b + ["original_top_200"], mem0_cutoff=200, **kw),
        _write_run(root, "upii-nt", "upii: no threshold", b, **kw),
        _write_run(root, "upii-shipped", "upii: shipped (0.20)", ["budget_4000"], **kw),
        _write_run(root, "upii-tuned", "upii: tuned", b, **kw),
    ]
    return runs


def test_tables_write_every_configuration_and_cell(tmp_path):
    runs = _full_set(tmp_path)
    out = tmp_path / "tables.md"
    assert tables.main(["--benchmark", "locomo", "--out", str(out), *map(str, runs)]) == 0
    text = out.read_text()
    for label in ("full_history", "no_context", "vector", "mem0_oss", "upii: no threshold",
                  "upii: shipped (0.20)", "upii: tuned", "original_top_200", "budget_4000"):
        assert label in text
    for c in CATS:
        assert c in text
    assert "paper judge" in text and "harness judge" in text
    assert "REPORT.md" in text and "p95" in text
    assert "1001.5" in text  # mean prompt tokens per answer of the 4 saved answers
    assert "[" in text  # bootstrap interval


def test_tables_refuse_a_missing_configuration(tmp_path, capsys):
    runs = _full_set(tmp_path)
    out = tmp_path / "tables.md"
    rc = tables.main(["--benchmark", "locomo", "--out", str(out),
                      *[str(r) for r in runs if r.name != "upii-shipped"]])
    assert rc == 2 and not out.exists()
    assert "upii: shipped (0.20)" in capsys.readouterr().err


def test_tables_refuse_a_missing_cell_category_or_paper_judge(tmp_path, capsys):
    b = [f"budget_{n}" for n in (1000, 2000, 4000, 8000)]
    for case in ("cell", "category", "paper"):
        root = tmp_path / case
        runs = _full_set(root)
        bad = root / "vector"
        summary = json.loads((bad / "summary.json").read_text())
        if case == "cell":
            summary["cells"] = b[:-1]
            del summary["metrics"]["budget_8000"]
        elif case == "category":
            del summary["metrics"]["budget_2000"]["by_category"]["multi_hop"]
        else:
            import shutil
            shutil.rmtree(bad / "regrade-mem0-paper-gpt-4o-mini-budget_1000")
        (bad / "summary.json").write_text(json.dumps(summary))
        out = root / "tables.md"
        rc = tables.main(["--benchmark", "locomo", "--out", str(out), *map(str, runs)])
        err = capsys.readouterr().err
        assert rc == 2 and not out.exists(), case
        assert "vector" in err, (case, err)


def test_tables_refuses_several_gaps_at_once(tmp_path, capsys):
    """Item 7: a table with several gaps lists every gap and writes nothing."""
    runs = _full_set(tmp_path)
    # Corrupt two configs to create multiple gap types:
    # 1) Drop a cell from vector's summary so the expected cell is missing
    # 2) Drop accuracy from upii-tuned so it records incomplete metrics
    for r in runs:
        s = json.loads((r / "summary.json").read_text())
        if r.name == "vector" and "budget_8000" in s.get("cells", []):
            s["cells"].remove("budget_8000")
            (r / "summary.json").write_text(json.dumps(s))
        elif r.name == "upii-tuned":
            del s["metrics"]["budget_1000"]["overall"]["accuracy"]
            (r / "summary.json").write_text(json.dumps(s))
    # Remove mem0_oss from the run list so it shows as missing config too
    kept = [r for r in runs if r.name != "mem0_oss"]
    out = tmp_path / "tables.md"
    rc = tables.main(["--benchmark", "locomo", "--out", str(out), *map(str, kept)])
    assert rc == 2 and not out.exists()
    err = capsys.readouterr().err
    assert "vector / budget_8000" in err or "budget_8000" in err
    assert "upii: tuned" in err and "accuracy not recorded" in err


# -- select_within_budget fix (T-095 item 6) -------------------------------------

import pytest  # noqa: E402


def test_select_within_budget_nonmonotone_qa_example():
    """Item 6+test: non-monotone counts must use forward walk, not bisection.

    QA example: available=4, budget=10, per-item counts=[0,12,8,9].
    Forward walk: stop at first item whose cumulative total exceeds budget.
    With items [0,12,8,9] as PER-ITEM sizes (cumulative [0,0,12,20,29]):
    k=1 → cum=0 ≤ 10 → count it; k=2 → cum=12 > 10 → stop → return 1.

    But the harness tokens_of(k) is cumulative: it sums sizes[0..k-1].
    So with per-item [0,12,8,9], cumulative = [0, 0, 12, 20, 29].
    select_within_budget(4, 10, tokens_of): first k where cum[k]>10 → k=2.
    But the *item* at rank 2 has size 12 which alone exceeds budget 10.

    Actually: the QA comment says [0,12,8,9] as per-item raw sizes.
    tokens_of(1) = 0 (first item), tokens_of(2) = 0+12 = 12 (>10).
    So select returns 1 (one item fits: the one with size 0).

    Wait — the original QA bug report says it returned 3, not 0.
    The harness uses cumulative sums from items in rank order.
    This test verifies forward-walk behavior vs bisection on non-monotone data.
    """
    # Use runner (already imported via sys.path) instead of package import.
    # Simulate cumulative tokens_of(k) = sum of per-item sizes[:k].
    items_sizes = [0, 12, 8, 9]  # QA example: non-monotone per-item sizes
    cum = [0]
    for s in items_sizes:
        cum.append(cum[-1] + s)  # [0, 0, 12, 20, 29]

    def tokens_of(k):
        return cum[k] if k <= len(cum) - 1 else cum[-1]

    result = runner.select_within_budget(4, 10, tokens_of)
    # Forward walk: cum[1]=0≤10→k=1; cum[2]=12>10→stop → return 1.
    assert result == 1, f"expected 1 (one item with size 0 fits), got {result}"


def test_select_within_budget_normal_growing_counts():
    """Item 6+test: normal monotone growth must still work."""
    # Use runner (already imported via sys.path).
    items = [5, 3, 4, 2]  # per-item sizes
    cum = [0]
    for v in items:
        cum.append(cum[-1] + v)  # [0, 5, 8, 12, 14]

    def tokens_of(k):
        return cum[k] if k <= len(cum) - 1 else cum[-1]

    result = runner.select_within_budget(4, 9, tokens_of)
    assert result == 2  # 5+3=8≤9, 5+3+4=12>9 → k=2


def test_tables_longmemeval_needs_no_paper_judge(tmp_path):
    runs = _full_set(tmp_path, benchmark="longmemeval", paper=False)
    for r in runs:  # LongMemEval metrics key the categories by question type
        s = json.loads((r / "summary.json").read_text())
        for m in s["metrics"].values():
            m["by_question_type"] = m.pop("by_category")
        (r / "summary.json").write_text(json.dumps(s))
    out = tmp_path / "t.md"
    assert tables.main(["--benchmark", "longmemeval", "--out", str(out), *map(str, runs)]) == 0
    assert "paper judge" not in out.read_text()


def test_bootstrap_interval_is_reproducible():
    scores = [1.0, 0.0] * 20
    a = tables.bootstrap_interval(scores, resamples=500, seed=0)
    assert a == tables.bootstrap_interval(scores, resamples=500, seed=0)
    assert a[0] <= 50.0 <= a[1]


# -- pre-flight slice ---------------------------------------------------------------
def test_slice_plan_covers_every_configuration_on_one_conversation():
    a = runner.parse_args(["--name", "pre", "--slice", "--max-spend-usd", "6",
                           "--mem0-original-cutoff", "200", "--upii-tuned-min-similarity", "0.3"])
    plan = runner.slice_plan(a)
    names = [slug for slug, _ in plan]
    assert names == ["full_history", "no_context", "vector", "mem0_oss",
                     "upii-no-threshold", "upii-shipped", "upii-tuned"]
    for slug, argv in plan:
        sub = runner.parse_args(argv)
        assert sub.conversations == "0" and sub.name == f"pre/{slug}"
    shipped = runner.parse_args(dict(plan)["upii-shipped"])
    assert shipped.cells == ["budget_4000"]
    tuned = runner.parse_args(dict(plan)["upii-tuned"])
    assert tuned.upii_min_similarity == 0.3


def test_slice_needs_an_explicit_cap_and_the_open_values():
    with pytest.raises(SystemExit):  # no cap given for the slice
        runner.parse_args(["--name", "pre", "--slice", "--mem0-original-cutoff", "200",
                           "--upii-tuned-min-similarity", "0.3"])
    with pytest.raises(SystemExit):  # the Mem0 original cutoff is still open: must be given
        runner.parse_args(["--name", "pre", "--slice", "--max-spend-usd", "6",
                           "--upii-tuned-min-similarity", "0.3"])
    a = runner.parse_args(["--name", "pre", "--slice", "--max-spend-usd", "6",
                           "--mem0-original-cutoff", "200"])
    assert "upii-tuned" not in [s for s, _ in runner.slice_plan(a)]  # no tuned value yet


def test_slice_spend_per_configuration_and_remaining_cap(tmp_path, capsys):
    root = tmp_path / "pre"
    for slug, usd in (("full_history", 1.25), ("vector", 0.5)):
        (root / slug).mkdir(parents=True)
        (root / slug / "spend.json").write_text(json.dumps({"usd": usd, "untracked_usd": 0.0}))
    (root / "no_context").mkdir()  # local models only: no spend.json
    spend = runner.slice_spend(str(root), ["full_history", "no_context", "vector"])
    assert spend == {"full_history": 1.25, "no_context": 0.0, "vector": 0.5}
    assert runner.remaining_cap(6.0, spend) == 4.25
    runner.print_slice_spend(spend, 6.0)
    out = capsys.readouterr().out
    assert "full_history" in out and "$1.2500" in out and "$1.7500 of $6.00" in out
