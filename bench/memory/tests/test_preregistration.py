"""Offline tests for the pre-registration (T-093): the refusal on a dirty tree, the
dev/test split, the tuned row on test only, and the retrieval-only threshold tuning.

No network, no model and no paid call. The end-to-end tuning test needs the pinned
harness and skips when it has not been fetched (python bench/memory/fetch.py).
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys

import pytest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, HERE)
sys.path.insert(1, os.path.join(REPO, "src"))

import fetch  # noqa: E402
import run as runner  # noqa: E402
import tables  # noqa: E402
import tune  # noqa: E402
from backends import BaseBackend  # noqa: E402

from test_cells_tables import _full_set, _write_run, harness  # noqa: E402


def git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
                        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"})


@pytest.fixture
def repo(tmp_path, monkeypatch, real_tree_check):
    """A committed checkout with src/ and bench/memory/, used as run.py's REPO."""
    r = tmp_path / "repo"
    (r / "src" / "upii").mkdir(parents=True)
    (r / "bench" / "memory").mkdir(parents=True)
    (r / "src" / "upii" / "x.py").write_text("x = 1\n")
    (r / "bench" / "memory" / "run.py").write_text("# run\n")
    (r / "bench" / "memory" / ".gitignore").write_text("results/\n")
    (r / "README.md").write_text("readme\n")
    git(r, "init", "-q")
    git(r, "add", "-A")
    git(r, "commit", "-q", "-m", "init")
    monkeypatch.setattr(runner, "REPO", str(r))
    return r


# -- refusal on a dirty tree ---------------------------------------------------------
def test_clean_tree_is_accepted(repo):
    runner.require_clean_tree()  # no exception
    (repo / "README.md").write_text("changed outside src and bench/memory\n")
    (repo / "bench" / "memory" / "results").mkdir()
    (repo / "bench" / "memory" / "results" / "out.json").write_text("{}")  # git-ignored
    runner.require_clean_tree()


@pytest.mark.parametrize("change", ["modified_src", "modified_bench", "staged", "untracked", "deleted"])
def test_dirty_tree_is_refused(repo, change):
    if change == "modified_src":
        (repo / "src" / "upii" / "x.py").write_text("x = 2\n")
    elif change == "modified_bench":
        (repo / "bench" / "memory" / "run.py").write_text("# edited\n")
    elif change == "staged":
        (repo / "src" / "upii" / "x.py").write_text("x = 3\n")
        git(repo, "add", "src/upii/x.py")
    elif change == "untracked":
        (repo / "bench" / "memory" / "new_backend.py").write_text("# new\n")
    elif change == "deleted":
        (repo / "src" / "upii" / "x.py").unlink()
    with pytest.raises(SystemExit, match="refusing to start"):
        runner.require_clean_tree()


def test_tree_that_git_cannot_read_counts_as_dirty(tmp_path, monkeypatch, real_tree_check):
    monkeypatch.setattr(runner, "REPO", str(tmp_path))  # not a git checkout
    with pytest.raises(SystemExit, match="refusing to start"):
        runner.require_clean_tree()


def _must_not_load(*_a, **_kw):
    raise AssertionError("the run went past the tree check")


def test_scored_run_refuses_a_dirty_tree_before_loading_anything(repo, monkeypatch):
    (repo / "src" / "upii" / "x.py").write_text("x = 4\n")
    monkeypatch.setattr(fetch, "load_lock", _must_not_load)
    args = runner.parse_args(["--backend", "full_history", "--name", "dirty"])
    with pytest.raises(SystemExit, match="refusing to start"):
        asyncio.run(runner.amain(args))
    with pytest.raises(SystemExit, match="refusing to start"):
        runner.main(["--backend", "upii", "--name", "dirty"])


def test_slice_refuses_a_dirty_tree(repo, monkeypatch):
    (repo / "bench" / "memory" / "run.py").write_text("# edited\n")
    monkeypatch.setattr(runner, "slice_plan", _must_not_load)
    args = runner.parse_args(["--name", "pre", "--slice", "--max-spend-usd", "6",
                              "--mem0-original-cutoff", "30"])
    with pytest.raises(SystemExit, match="refusing to start"):
        asyncio.run(runner.run_slice(args))


def test_tuning_refuses_a_dirty_tree(repo, monkeypatch):
    (repo / "bench" / "memory" / "untracked.py").write_text("# new\n")
    monkeypatch.setattr(fetch, "load_lock", _must_not_load)
    with pytest.raises(SystemExit, match="refusing to start"):
        asyncio.run(tune.tune(tune.parse_args(["--name", "t"])))


# -- the split ------------------------------------------------------------------------
def test_split_is_the_pre_registered_one():
    assert runner.DEV_CONVERSATIONS == (0, 1, 2)
    assert runner.TEST_CONVERSATIONS == (3, 4, 5, 6, 7, 8, 9)
    assert runner.split_of(["0", "2"]) == "dev"
    assert runner.split_of([3, 9]) == "test"
    assert runner.split_of([2, 3]) == "mixed"
    assert runner.split_of([10]) == "mixed"


def test_a_run_defaults_to_the_test_conversations():
    a = runner.parse_args(["--backend", "vector", "--name", "x"])
    assert a.conversations == "3,4,5,6,7,8,9" and a.split == "test"
    s = runner.run_settings(a)
    assert s["split"] == "test" and s["conversations"] == [3, 4, 5, 6, 7, 8, 9]
    d = runner.parse_args(["--backend", "vector", "--name", "x", "--conversations", "0,1,2"])
    assert d.split == "dev"


def test_a_run_never_covers_both_sides():
    with pytest.raises(SystemExit):
        runner.parse_args(["--backend", "vector", "--name", "x", "--conversations", "0,1,2,3"])
    with pytest.raises(SystemExit):
        runner.parse_args(["--backend", "vector", "--name", "x", "--conversations", "0,1,2,3,4,5,6,7,8,9"])


def test_tuned_row_runs_on_test_only():
    tuned = ["--backend", "upii", "--upii-row", "tuned", "--upii-min-similarity", "0.3", "--name", "x"]
    assert runner.parse_args(tuned).split == "test"
    with pytest.raises(SystemExit):
        runner.parse_args(tuned + ["--conversations", "0"])
    # the other rows may run on dev, labelled dev
    assert runner.parse_args(["--backend", "upii", "--name", "x", "--conversations", "1"]).split == "dev"


def test_preflight_slice_stays_on_dev_and_is_labelled_not_reported():
    a = runner.parse_args(["--name", "pre", "--slice", "--max-spend-usd", "6",
                           "--mem0-original-cutoff", "30", "--upii-tuned-min-similarity", "0.3"])
    for slug, argv in runner.slice_plan(a):
        sub = runner.parse_args(argv)
        assert sub.split == "pre-flight", slug
    with pytest.raises(SystemExit):  # the slice never touches a test conversation
        runner.parse_args(["--name", "pre", "--slice", "--max-spend-usd", "6",
                           "--mem0-original-cutoff", "30", "--conversations", "3"])
    with pytest.raises(SystemExit):  # --preflight cannot relabel a test run
        runner.parse_args(["--backend", "vector", "--name", "x", "--preflight"])


def test_longmemeval_has_no_split():
    a = runner.parse_args(["--benchmark", "longmemeval", "--backend", "vector", "--name", "x"])
    assert a.split is None and runner.run_settings(a)["conversations"] is None


def test_report_states_the_split():
    assert "test (conversations 3-9)" in runner.split_line({"benchmark": "locomo", "split": "test"})
    assert "not a test result" in runner.split_line({"benchmark": "locomo", "split": "dev"})
    assert "not reported" in runner.split_line({"benchmark": "locomo", "split": "pre-flight"})
    assert "not recorded" in runner.split_line({"benchmark": "locomo"})


# -- tables: one side of the split, tuned on test only -----------------------------------
def test_test_table_is_labelled(tmp_path):
    runs = _full_set(tmp_path)
    out = tmp_path / "t.md"
    assert tables.main(["--benchmark", "locomo", "--out", str(out), *map(str, runs)]) == 0
    assert "Split: test conversations (3-9)." in out.read_text()


def test_dev_table_refuses_the_tuned_row(tmp_path, capsys):
    runs = _full_set(tmp_path, split="dev")
    assert tables.main(["--benchmark", "locomo", "--out", str(tmp_path / "t.md"), *map(str, runs)]) == 2
    assert "tuned row is reported on test conversations only" in capsys.readouterr().err


def test_tables_refuse_runs_from_both_sides_or_without_a_split(tmp_path, capsys):
    runs = _full_set(tmp_path)
    other = tmp_path / "other"
    other.mkdir()
    runs[2] = _write_run(other, "vector", "vector", [f"budget_{n}" for n in (1000, 2000, 4000, 8000)],
                         split="dev")
    assert tables.main(["--benchmark", "locomo", "--out", str(tmp_path / "t.md"), *map(str, runs)]) == 2
    assert "different sides of the split" in capsys.readouterr().err
    old = tmp_path / "old"
    old.mkdir()
    runs = _full_set(old, split=None)
    assert tables.main(["--benchmark", "locomo", "--out", str(tmp_path / "t.md"), *map(str, runs)]) == 2
    assert "no dev/test split recorded" in capsys.readouterr().err


# -- tuning: pure parts --------------------------------------------------------------
def words(text: str) -> int:
    return len(text.split())


def test_evidence_ids_split_joined_entries_and_drop_repeats():
    assert tune.evidence_ids({"evidence": ["D1:3", "D2:4; D2:5", "D1:3"]}) == ["D1:3", "D2:4", "D2:5"]
    assert tune.evidence_ids({"evidence": []}) == []
    assert tune.evidence_ids({}) == []


def test_hit_needs_every_evidence_turn_in_full_within_the_budget():
    items = [{"memory": "A: the dog is called Max"}, {"memory": "B: nice"},
             {"memory": "A: he is three years old"}]
    block = lambda xs: "\n".join(x["memory"] for x in xs)
    ev = ["A: the dog is called Max", "A: he is three years old"]
    r = tune.score_question(items, block, words, ev, [6, 8, 100])
    assert r["6"] == {"memories": 1, "memory_tokens": 6, "all": False, "any": True}
    assert r["8"]["memories"] == 2 and not r["8"]["all"] and r["8"]["any"]
    assert r["100"]["memories"] == 3 and r["100"]["all"]
    # a turn cut in half by a chunk boundary is not a hit
    half = [{"memory": "A: the dog is"}]
    assert not tune.score_question(half, block, words, ev[:1], [100])["100"]["any"]
    # nothing fits: no hit, no tokens
    assert tune.score_question(items, block, words, ev, [1])["1"] == {
        "memories": 0, "memory_tokens": 0, "all": False, "any": False}


def _agg(hits_by_label: dict, n: int, tokens: dict | None = None) -> dict:
    tokens = tokens or {}
    return {lab: {"4000": {"questions": n, "hits_all": h, "hits_any": h,
                           "memory_tokens": {"mean": tokens.get(lab, 1000)}}}
            for lab, h in hits_by_label.items()}


def test_selection_takes_the_highest_threshold_within_one_point():
    c = (None, 0.10, 0.20, 0.30)
    # 200 questions: one point is two questions
    assert tune.select(_agg({"none": 100, "0.10": 100, "0.20": 98, "0.30": 97}, 200), c) == 0.20
    assert tune.select(_agg({"none": 100, "0.10": 99, "0.20": 97, "0.30": 101}, 200), c) == 0.30
    # every threshold costs more than a point: no threshold is chosen
    assert tune.select(_agg({"none": 100, "0.10": 97, "0.20": 90, "0.30": 80}, 200), c) is None


def test_selection_compares_exact_fractions():
    c = (None, 0.10)
    # 3 questions: losing one is 33 points, far past the line, whatever the rounding
    assert tune.select(_agg({"none": 3, "0.10": 2}, 3), c) is None
    # 100 questions: exactly one point below is still in
    assert tune.select(_agg({"none": 50, "0.10": 49}, 100), c) == 0.10


def test_selection_ties_go_to_fewer_tokens():
    c = (0.20, 0.20)  # the same threshold listed twice is the only possible tie
    agg = {"0.20": {"4000": {"questions": 10, "hits_all": 5, "hits_any": 5,
                             "memory_tokens": {"mean": 900}}},
           "none": {"4000": {"questions": 10, "hits_all": 5, "hits_any": 5,
                             "memory_tokens": {"mean": 1000}}}}
    assert tune.select(agg, c) == 0.20


def test_aggregate_rates():
    rec = [{"results": {"none": {"4000": {"memories": 2, "memory_tokens": 100, "all": True, "any": True}}}},
           {"results": {"none": {"4000": {"memories": 1, "memory_tokens": 50, "all": False, "any": True}}}}]
    a = tune.aggregate(rec, (None,), [4000])["none"]["4000"]
    assert a["evidence_hit_rate"] == 50.0 and a["any_turn_rate"] == 100.0
    assert a["hits_all"] == 1 and a["memory_tokens"]["mean"] == 75.0


def test_tuning_refuses_test_conversations():
    assert tune.parse_args(["--name", "t"]).conversation_list == [0, 1, 2]
    for conv in ("3", "0,3", "9"):
        with pytest.raises(SystemExit):
            tune.parse_args(["--name", "t", "--conversations", conv])


def test_candidates_and_rule_are_the_pre_registered_ones():
    assert tune.CANDIDATES == (None, 0.10, 0.15, 0.20, 0.25, 0.30, 0.35, 0.40)
    assert tune.TOLERANCE_POINTS == 1 and tune.SELECTION_BUDGET == 4000
    assert "1 percentage point" in tune.SELECTION_RULE and "fewer mean memory tokens" in tune.SELECTION_RULE


# -- tuning end to end, with the real harness and a fake retrieval backend --------------
class ScoredBackend(BaseBackend):
    """Every turn comes back, ranked; turn i scores 0.9 - 0.1 * i. min_similarity filters."""

    name = "scored"

    def __init__(self):
        super().__init__()
        self.min_similarity = None
        self.searches = 0

    def _search(self, query, user_id, top_k):
        self.searches += 1
        out = [{"id": t["id"], "memory": t["text"], "score": round(0.9 - 0.1 * i, 2),
                "created_at": t["created_at"]} for i, t in enumerate(self.turns[user_id])]
        if self.min_similarity is not None:
            out = [r for r in out if r["score"] >= self.min_similarity]
        return out[:top_k]


MINI = [{
    "conversation": {
        "speaker_a": "Ann", "speaker_b": "Bo",
        "session_1_date_time": "1:56 pm on 8 May, 2023",
        "session_1": [
            {"speaker": "Ann", "dia_id": "D1:1", "text": "My dog is called Max."},
            {"speaker": "Bo", "dia_id": "D1:2", "text": "Nice name."},
            {"speaker": "Ann", "dia_id": "D1:3", "text": "He turned three in April."},
            {"speaker": "Bo", "dia_id": "D1:4", "text": "I have a cat called Tom."},
            {"speaker": "Ann", "dia_id": "D1:5", "text": "Tom sounds lovely."},
            {"speaker": "Bo", "dia_id": "D1:6", "text": "He sleeps all day."},
            {"speaker": "Ann", "dia_id": "D1:7", "text": "Max runs all day."},
        ],
    },
    "qa": [
        {"question": "What is Ann's dog called?", "answer": "Max", "evidence": ["D1:1"], "category": 1},
        {"question": "How old is Max?", "answer": "three", "evidence": ["D1:1", "D1:3"], "category": 2},
        {"question": "What does Max do all day?", "answer": "runs", "evidence": ["D1:7"], "category": 1},
        {"question": "No evidence here", "answer": "x", "evidence": [], "category": 1},
        {"question": "Bad id", "answer": "x", "evidence": ["D9:9"], "category": 1},
        {"question": "Adversarial", "answer": "x", "evidence": ["D1:2"], "category": 5},
    ],
}]


def test_tuning_end_to_end_is_retrieval_only_and_writes_the_log(tmp_path, monkeypatch):
    harness()
    data = tmp_path / "mini.json"
    data.write_text(json.dumps(MINI))
    monkeypatch.setattr(fetch, "verify_dataset", lambda name, lock: str(data))
    backend = ScoredBackend()
    monkeypatch.setattr(tune, "make_backend", lambda name, **kw: backend)
    monkeypatch.setattr(tune, "HERE", str(tmp_path))

    def no_model(*_a, **_kw):
        raise AssertionError("tuning called a model")
    monkeypatch.setattr(runner, "make_llm", no_model)

    log = asyncio.run(tune.tune(tune.parse_args(["--name", "t", "--conversations", "0"])))
    out = tmp_path / "results" / "t"
    saved = json.loads((out / "tuning_log.json").read_text())
    assert saved == json.loads(json.dumps(log))
    assert (out / "TUNING.md").exists() and (out / "per_question.json").exists()
    assert saved["split"] == "dev" and saved["conversations"] == [0]
    assert saved["answerer"] is None and saved["judge"] is None and saved["paid_calls"] == 0
    assert saved["questions"] == 3  # category 5 not scored; two questions left out
    assert {e["reason"] for e in saved["excluded"]} == {"no evidence ids",
                                                       "evidence id not a turn: D9:9"}
    assert saved["candidates"] == ["none", "0.10", "0.15", "0.20", "0.25", "0.30", "0.35", "0.40"]
    assert backend.searches == 3 * len(tune.CANDIDATES)
    for key in ("selection_rule", "selection_metric", "evidence_hit", "tolerance_points",
                "upii_commit", "harness_commit", "dataset_sha256", "chosen", "results"):
        assert key in saved, key
    none = saved["results"]["none"]["4000"]
    assert none["hits_all"] == 3  # every turn fits in 4,000 tokens
    # D1:7 is the last turn (score 0.30): from 0.35 up the third question misses
    assert saved["results"]["0.35"]["4000"]["hits_all"] == 2
    assert saved["results"]["0.35"]["4000"]["hits_any"] == 2
    # 0.30 keeps every hit; 0.35 loses one of three (33 points): the rule picks 0.30
    assert saved["chosen"] == {"threshold": 0.30, "label": "0.30"}
    with pytest.raises(SystemExit, match="already has a tuning log"):
        asyncio.run(tune.tune(tune.parse_args(["--name", "t", "--conversations", "0"])))
