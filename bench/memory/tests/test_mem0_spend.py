"""Offline tests for Mem0 extraction on gpt-4o-mini and the spend guard that counts it (T-091).

No network and no paid calls: every OpenAI response here is a fake with a ``usage``
block, and OPENAI_API_KEY is a dummy value. Run with the benchmark venv:
    bench/memory/.venv/bin/python -m pytest bench/memory/tests -q
Tests that drive a whole run need the pinned harness (python bench/memory/fetch.py).
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
import types

import pytest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, HERE)
sys.path.insert(1, os.path.join(REPO, "src"))

import fetch  # noqa: E402
import run as runner  # noqa: E402
from backends.mem0_oss import (LIBRARY_FIXED, OPENAI_LLM_SOURCES, Mem0OSSBackend,  # noqa: E402
                               mem0_config)

T0 = 1683554160
MODEL = "gpt-4o-mini"


def arun(coro):
    return asyncio.run(coro)


def msgs(*texts):
    return [{"role": "user", "content": t} for t in texts]


def usage_response(n_in=10_000, n_out=500, content='{"memory": []}'):
    """What OpenAI's client returns, reduced to what mem0 and the guard read."""
    msg = types.SimpleNamespace(content=content, tool_calls=None)
    return types.SimpleNamespace(
        usage=types.SimpleNamespace(prompt_tokens=n_in, completion_tokens=n_out),
        choices=[types.SimpleNamespace(message=msg)])


class FakeCompletions:
    """Stands in for mem0's own synchronous OpenAI client; counts calls that were started."""

    def __init__(self, **resp_kw):
        self.started = 0
        self.resp_kw = resp_kw

    def create(self, *a, **kw):
        self.started += 1
        return usage_response(**self.resp_kw)


class FakeMem0:
    """mem0's Memory, reduced to the one extraction call its add() makes."""

    def __init__(self, completions):
        self.llm = types.SimpleNamespace(
            client=types.SimpleNamespace(chat=types.SimpleNamespace(completions=completions)))

    def add(self, messages, *, user_id, metadata=None):
        self.llm.client.chat.completions.create(model=MODEL, messages=messages)
        return {"results": []}

    def search(self, query, *, top_k, filters, threshold):
        return {"results": []}

    def delete_all(self, user_id):
        return None


@pytest.fixture()
def spend(tmp_path, monkeypatch):
    def make(cap):
        s = runner.Spend(str(tmp_path / "spend.json"), cap_usd=cap)
        monkeypatch.setattr(runner, "SPEND", s)
        return s
    return make


def guarded_backend(completions):
    return Mem0OSSBackend(llm_provider="openai", memory=FakeMem0(completions),
                          wrap_create=lambda create: runner.guard_extraction(create, MODEL))


# -- the guard counts and stops on extraction spend --------------------------------------
def test_guard_counts_extraction_calls_on_their_own(spend):
    s = spend(1.0)
    b = guarded_backend(FakeCompletions(n_in=10_000, n_out=500))
    for _ in range(3):
        arun(b.add(msgs("A: hi"), "u", timestamp=T0))
    per_call = 10_000 * 0.15 / 1e6 + 500 * 0.60 / 1e6
    ext = s.data["extraction"]
    assert ext["calls"] == 3 and ext["input_tokens"] == 30_000 and ext["output_tokens"] == 1500
    assert abs(ext["usd"] - 3 * per_call) < 1e-12
    assert s.data["calls"] == 3 and abs(s.usd - 3 * per_call) < 1e-12  # and in the totals
    on_disk = json.load(open(s.path))
    assert on_disk["extraction"]["calls"] == 3  # kept for --resume


def test_guard_trips_on_simulated_extraction_spend(spend):
    # Each fake call costs US$0.0018; a US$0.005 cap is reached on the third.
    s = spend(0.005)
    fake = FakeCompletions(n_in=10_000, n_out=500)
    b = guarded_backend(fake)
    arun(b.add(msgs("A: one"), "u", timestamp=T0))
    arun(b.add(msgs("A: two"), "u", timestamp=T0))
    # The backend turns ordinary errors into a failed chunk (None); the stop must get through.
    with pytest.raises(runner.BudgetExceeded):
        arun(b.add(msgs("A: three"), "u", timestamp=T0))
    assert fake.started == 3
    # Over the cap, the next extraction call is never started.
    with pytest.raises(runner.BudgetExceeded):
        arun(b.add(msgs("A: four"), "u", timestamp=T0))
    assert fake.started == 3
    assert s.data["extraction"]["calls"] == 3


def test_guard_counts_correctly_from_many_threads(spend):
    s = spend(1000.0)
    guarded = runner.guard_extraction(FakeCompletions(n_in=1000, n_out=100).create, MODEL)
    threads = [threading.Thread(target=lambda: [guarded(messages=[]) for _ in range(50)])
               for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert s.data["extraction"]["calls"] == 400 == s.data["calls"]
    assert s.data["extraction"]["input_tokens"] == 400_000


def test_guard_refuses_without_a_spend_guard_or_a_price(monkeypatch):
    monkeypatch.setattr(runner, "SPEND", None)
    fake = FakeCompletions()
    with pytest.raises(runner.BudgetExceeded):
        runner.guard_extraction(fake.create, MODEL)(messages=[])
    assert fake.started == 0
    with pytest.raises(SystemExit):
        runner.guard_extraction(fake.create, "gpt-5-mini")  # no price: never called unguarded


def test_backend_refuses_openai_without_the_guard_hook():
    with pytest.raises(ValueError, match="wrap_create"):
        Mem0OSSBackend(llm_provider="openai", memory=FakeMem0(FakeCompletions()))


def test_backend_refuses_openrouter(monkeypatch):
    # mem0's OpenAI client sends every call to OpenRouter when this is set.
    monkeypatch.setenv("OPENROUTER_API_KEY", "x")
    with pytest.raises(ValueError, match="OPENROUTER_API_KEY"):
        guarded_backend(FakeCompletions())


def test_guard_wraps_the_client_real_mem0_calls(spend, tmp_path, monkeypatch):
    """With the real mem0 library: its add() makes its extraction call through the client the
    backend wrapped, so the guard sees it. The client's create is replaced by a fake first."""
    pytest.importorskip("mem0")
    try:
        from upii.analysis.embeddings import model_is_cached, prefer_offline_if_cached
        if not model_is_cached("sentence-transformers/all-MiniLM-L6-v2"):
            pytest.skip("MiniLM is not cached")
        prefer_offline_if_cached("sentence-transformers/all-MiniLM-L6-v2")
    except ImportError:
        pytest.skip("upii is not importable")
    from mem0 import Memory
    monkeypatch.setenv("OPENAI_API_KEY", "test-not-a-key")
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    s = spend(1.0)
    memory = Memory.from_config(mem0_config(str(tmp_path / "m"), MODEL, provider="openai"))
    fake = FakeCompletions(n_in=2000, n_out=50, content='{"memory": [{"text": "A has a dog"}]}')
    memory.llm.client.chat.completions.create = fake.create  # no network from here on
    b = Mem0OSSBackend(llm_provider="openai", memory=memory,
                       wrap_create=lambda create: runner.guard_extraction(create, MODEL))
    assert arun(b.add(msgs("A: my dog is called Max"), "u", timestamp=T0)) is not None
    assert fake.started >= 1
    assert s.data["extraction"]["calls"] == fake.started
    arun(b.close())


# -- configuration ------------------------------------------------------------------------
def test_openai_config_names_gpt_4o_mini_and_pins_the_endpoint():
    cfg = mem0_config("/tmp/x", MODEL, provider="openai")
    llm = cfg["llm"]
    assert llm["provider"] == "openai"
    assert llm["config"]["model"] == "gpt-4o-mini"  # never mem0 2.2.1's gpt-5-mini default
    assert llm["config"]["openai_base_url"] == "https://api.openai.com/v1"
    assert llm["config"]["temperature"] == 0
    assert cfg["embedder"]["provider"] == "huggingface"  # embeddings stay local
    assert cfg["vector_store"]["provider"] == "qdrant"
    assert "api_key" not in json.dumps(cfg)


def test_backend_default_model_follows_the_provider():
    b = guarded_backend(FakeCompletions())
    assert b.config_record["config"]["llm"]["config"]["model"] == MODEL
    local = Mem0OSSBackend(memory=FakeMem0(FakeCompletions()))
    assert local.config_record["config"]["llm"]["provider"] == "ollama"
    assert local.config_record["config"]["llm"]["config"]["model"] == runner.MEM0_LOCAL_MODEL
    for x in (b, local):
        arun(x.close())


def test_backend_records_its_config_and_sources():
    b = guarded_backend(FakeCompletions())
    rec = b.config_record
    assert rec["llm_provider"] == "openai"
    assert set(rec["sources"]) == {"model", "temperature", "top_p", "max_tokens", "openai_base_url"}
    assert rec["sources"] == OPENAI_LLM_SOURCES
    assert rec["library_fixed"] == LIBRARY_FIXED == {"recent_messages_m": 10, "similar_memories_s": 10}
    arun(b.close())


# -- arguments: caps, data rule, slice ------------------------------------------------------
def args(*argv):
    return runner.parse_args(["--name", "x", *argv])


def test_per_backend_caps():
    assert args("--backend", "mem0_oss", "--mem0-original-cutoff", "200").max_spend_usd == 24.0
    assert args("--backend", "mem0_oss", "--mem0-original-cutoff", "200",
                "--mem0-llm-url", "openai").max_spend_usd == 24.0
    for b in ("full_history", "vector", "upii", "no_context"):
        assert args("--backend", b).max_spend_usd == 15.0
    # An explicit cap still wins.
    assert args("--backend", "mem0_oss", "--mem0-original-cutoff", "200",
                "--max-spend-usd", "3").max_spend_usd == 3.0


def test_mem0_model_follows_the_extraction_url():
    a = args("--backend", "mem0_oss", "--mem0-original-cutoff", "200", "--mem0-llm-url", "openai")
    assert a.mem0_llm == "gpt-4o-mini"
    assert args("--backend", "mem0_oss", "--mem0-original-cutoff", "200").mem0_llm == "qwen3.8:27b"
    assert runner.run_settings(a)["mem0_llm_url"] == "openai"


def test_mem0_llm_url_is_for_mem0_only():
    with pytest.raises(SystemExit):
        args("--backend", "vector", "--mem0-llm-url", "openai")


@pytest.mark.parametrize("extra", [["--mem0-llm-url", "openai"], ["--answerer-url", "openai"],
                                   ["--judge-url", "openai"]])
def test_longmemeval_never_goes_to_openai(extra):
    with pytest.raises(SystemExit):
        args("--benchmark", "longmemeval", "--backend", "mem0_oss", "--mem0-original-cutoff", "200",
             *extra)


def test_slice_passes_the_extraction_url_to_mem0_only_and_caps_it():
    a = runner.parse_args(["--name", "pre", "--slice", "--max-spend-usd", "40",
                           "--mem0-original-cutoff", "200", "--mem0-llm-url", "openai"])
    plan = dict(runner.slice_plan(a))
    mem0 = runner.parse_args(plan["mem0_oss"])
    assert mem0.mem0_llm_url == "openai" and mem0.mem0_llm == "gpt-4o-mini"
    for slug, argv in plan.items():
        if slug != "mem0_oss":
            assert "--mem0-llm-url" not in argv and runner.parse_args(argv).mem0_llm_url == "ollama"
    # Proposal: a configuration never gets more than its own cap, nor more than the slice has left.
    assert runner.slice_cap("mem0_oss", 40.0) == 24.0
    assert runner.slice_cap("vector", 40.0) == 15.0
    assert runner.slice_cap("upii-shipped", 40.0) == 15.0
    assert runner.slice_cap("mem0_oss", 5.0) == 5.0


# -- a whole run, with fakes (needs the pinned harness) --------------------------------------
class FakeLLM:
    model = "fake"

    async def generate(self, system="", user=""):
        return "ANSWER: Max"

    async def generate_structured(self, system="", user=""):
        return {"label": "CORRECT", "reasoning": "ok"}


def harness():
    lock = fetch.load_lock()
    if fetch.harness_commit(fetch.HARNESS_DIR) != lock["harness"]["commit"]:
        pytest.skip("pinned harness not fetched (python bench/memory/fetch.py)")
    try:
        fetch.verify_dataset("locomo", lock)
    except SystemExit:
        pytest.skip("LoCoMo not fetched (python bench/memory/fetch.py)")
    pytest.importorskip("openai")


@pytest.fixture()
def fake_run(tmp_path, monkeypatch):
    """amain with fake answerer and judge, and mem0_oss on a fake Memory whose extraction
    client is the one the guard wraps. Nothing leaves the machine."""
    harness()
    monkeypatch.setattr(runner, "HERE", str(tmp_path))
    monkeypatch.setenv("OPENAI_API_KEY", "test-not-a-key")
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setattr(runner, "make_llm", lambda *a, **k: FakeLLM())
    fake = FakeCompletions(n_in=10_000, n_out=500)
    seen = {}

    def make_backend(name, **kwargs):
        seen.update(kwargs)
        return Mem0OSSBackend(memory=FakeMem0(fake), **kwargs)
    monkeypatch.setattr(runner, "make_backend", make_backend)
    return types.SimpleNamespace(root=tmp_path, fake=fake, seen=seen)


RUN_ARGS = ["--backend", "mem0_oss", "--mem0-original-cutoff", "10", "--mem0-llm-url", "openai",
            "--conversations", "0", "--max-questions", "1", "--budgets", "1000",
            "--answerer-url", "http://127.0.0.1:1/v1", "--judge-url", "http://127.0.0.1:1/v1"]


def test_run_output_records_the_mem0_config_and_extraction_spend(fake_run):
    summary = arun(runner.amain(runner.parse_args(["--name", "rec", *RUN_ARGS])))
    assert fake_run.seen["llm_provider"] == "openai"
    on_disk = json.load(open(fake_run.root / "results" / "rec" / "summary.json"))
    for s in (summary, on_disk):
        rec = s["mem0_config"]
        assert rec["llm_provider"] == "openai"
        assert rec["config"]["llm"]["config"]["model"] == "gpt-4o-mini"
        assert rec["config"]["llm"]["config"]["temperature"] == 0
        assert rec["sources"]["temperature"].startswith("Mem0 paper")
        assert rec["library_fixed"] == {"recent_messages_m": 10, "similar_memories_s": 10}
        assert s["mem0_llm_url"] == "openai" and s["mem0_llm"] == "gpt-4o-mini"
        # Local answerer and judge, yet the guard is on: extraction is paid.
        assert s["spend"]["extraction"]["calls"] == fake_run.fake.started > 0
        assert s["spend"]["cap_usd"] == 24.0
        assert "test-not-a-key" not in json.dumps(s)
    report = (fake_run.root / "results" / "rec" / "REPORT.md").read_text()
    assert "test-not-a-key" not in report


def test_run_stops_when_extraction_reaches_the_cap(fake_run):
    with pytest.raises(runner.BudgetExceeded):
        arun(runner.amain(runner.parse_args(["--name", "trip", *RUN_ARGS, "--max-spend-usd", "0.005"])))
    spent = json.load(open(fake_run.root / "results" / "trip" / "spend.json"))
    assert spent["extraction"]["calls"] == fake_run.fake.started == 3  # the whole run stopped
    assert not (fake_run.root / "results" / "trip" / "summary.json").exists()


def test_local_extraction_needs_no_guard(fake_run):
    a = runner.parse_args(["--name", "local", *[x for x in RUN_ARGS if x not in ("--mem0-llm-url", "openai")]])
    summary = arun(runner.amain(a))
    assert summary["spend"] is None
    assert "wrap_create" not in fake_run.seen
    assert summary["mem0_config"]["config"]["llm"]["provider"] == "ollama"


# -- resumed runs: marker and cap history ---------------------------------------------------
def test_spend_keeps_every_cap_a_resumed_run_was_started_with(tmp_path):
    p = str(tmp_path / "spend.json")
    first = runner.Spend(p, cap_usd=15.0)
    first.add("gpt-4o-mini", 1000, 100)
    again = runner.Spend(p, cap_usd=24.0, resumed=True)
    assert again.data["cap_usd"] == 24.0 and again.cap == 24.0  # the cap in force now
    hist = json.load(open(p))["cap_history"]
    assert [(e["cap_usd"], e["resumed"]) for e in hist] == [(15.0, False), (24.0, True)]
    assert all(e["started"] for e in hist)
    assert again.data["calls"] == 1  # counting carried on


def test_spend_json_from_before_cap_history_keeps_its_saved_cap(tmp_path):
    p = tmp_path / "spend.json"
    p.write_text(json.dumps({"input_tokens": 0, "output_tokens": 0, "calls": 0, "usd": 0.0,
                             "untracked_usd": 0.0, "cap_usd": 15.0}))
    runner.Spend(str(p), cap_usd=24.0, resumed=True)
    hist = json.load(open(p))["cap_history"]
    assert [(e["cap_usd"], e["resumed"]) for e in hist] == [(15.0, False), (24.0, True)]
    assert hist[0]["started"] is None  # not recorded by the older format


def test_resumed_run_is_marked_and_reports_its_cap_history(fake_run):
    out = fake_run.root / "results" / "res"
    with pytest.raises(runner.BudgetExceeded):
        arun(runner.amain(runner.parse_args(["--name", "res", *RUN_ARGS, "--max-spend-usd", "0.005"])))
    summary = arun(runner.amain(runner.parse_args(
        ["--name", "res", *RUN_ARGS, "--max-spend-usd", "5", "--resume"])))
    on_disk = json.load(open(out / "summary.json"))
    for s in (summary, on_disk):
        assert s["resumed"] is True
        assert [(e["cap_usd"], e["resumed"]) for e in s["spend"]["cap_history"]] == [
            (0.005, False), (5.0, True)]
        assert s["spend"]["cap_usd"] == 5.0
    report = (out / "REPORT.md").read_text()
    assert "**Resumed run:**" in report and "`--resume`" in report
    assert "Spend cap history (oldest first): $0.01 (start " in report  # 0.005 to 2 places
    assert "$5.00 (resumed " in report


def test_fresh_run_is_marked_not_resumed(fake_run):
    summary = arun(runner.amain(runner.parse_args(["--name", "fresh", *RUN_ARGS])))
    assert summary["resumed"] is False
    assert [(e["cap_usd"], e["resumed"]) for e in summary["spend"]["cap_history"]] == [(24.0, False)]
    report = (fake_run.root / "results" / "fresh" / "REPORT.md").read_text()
    assert "- Resumed run: no (started fresh)" in report
    assert "Spend cap history (oldest first): $24.00 (start " in report
