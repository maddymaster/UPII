#!/usr/bin/env python3
"""Run LoCoMo or LongMemEval from the pinned memory-benchmarks harness on one backend.

The harness's own ingest, answer prompt, judge prompt and metrics are used as they
are; only the memory client is replaced by a backend from bench/memory/backends.
Inputs are checked against HARNESS.lock before anything runs.

Writes bench/memory/results/<name>/:
    REPORT.md     summary, settings, pins and model digests
    summary.json  the same, machine-readable
    raw/          per-question JSON from the harness
None of it is committed (results/ is git-ignored).

Examples:
    # full-history baseline, LoCoMo, all 10 conversations, local models
    python bench/memory/run.py --benchmark locomo --backend full_history --name locomo-full-local

    # one-conversation smoke test of another backend, at every context budget
    python bench/memory/run.py --benchmark locomo --backend vector --conversations 0 --max-questions 5 --name smoke-vector

    # the pre-flight slice: one conversation for every configuration, under one spend cap
    python bench/memory/run.py --slice --name preflight --max-spend-usd CAP --mem0-original-cutoff N \
        --answerer-url openai --judge-url openai

Every backend except full_history and no_context is answered at token budgets of the
memory block (see TOKEN_BUDGETS) instead of item cutoffs; mem0_oss also gets one cell at
the harness's original item cutoff (--mem0-original-cutoff). Results go under labels
such as budget_4000, original_top_200, all (full history) and no_context.

Models are reached through OpenAI-compatible endpoints. Local Ollama is the default.
The answerer URL comes from --answerer-url or the UPII_BENCH_ANSWERER_URL environment
variable; the judge URL from --judge-url. For OpenAI, pass --answerer-url openai /
--judge-url openai and set OPENAI_API_KEY; that sends the public benchmark text to
OpenAI and costs money (see METHOD.md). mem0_oss extraction goes to OpenAI gpt-4o-mini only
with --mem0-llm-url openai (LoCoMo only); the spend guard counts those calls too.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import platform
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import uuid
from datetime import datetime, timezone
from importlib import metadata as importlib_metadata

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, HERE)  # backends, fetch
if os.path.join(REPO, "src") not in sys.path:
    sys.path.insert(1, os.path.join(REPO, "src"))

import fetch  # noqa: E402
from backends import BACKENDS, make_backend  # noqa: E402

# Local default (see METHOD.md): the answerer needs a long context (full-history prompts are long),
# so serve it with a large enough context; the judge's prompts are short.
DEFAULT_ANSWERER = "qwen3.6:35b-a3b-mtp-q4_K_M"
DEFAULT_ANSWERER_URL = "http://127.0.0.1:11545/v1"
ANSWERER_URL_ENV = "UPII_BENCH_ANSWERER_URL"  # overrides the default; --answerer-url overrides both
DEFAULT_JUDGE = "qwen3.8:27b"
DEFAULT_JUDGE_URL = "http://127.0.0.1:11434/v1"
MEM0_LLM_URL = "http://127.0.0.1:11434/v1"  # mem0_oss fact extraction: this machine's Ollama (default)
MEM0_OPENAI_MODEL = "gpt-4o-mini"  # mem0_oss with --mem0-llm-url openai: the Mem0 paper's model
MEM0_LOCAL_MODEL = "qwen3.8:27b"
OPENAI_URL = "https://api.openai.com/v1"
# Conservative estimate for the context guard (characters per token; real ratios vary by
# tokenizer and prompt, and are higher than this for most text).
CHARS_PER_TOKEN = 3.0
RESERVED_TOKENS = 4096  # the harness asks for up to 4096 output tokens
UNLIMITED = 100_000  # "cutoff" that keeps every memory (full-history backend)

# Context budgets: tokens of the memory block in the answer prompt, counted with one
# tokenizer for every backend. Results are taken in rank order until the first one that
# does not fit; the harness then sorts what was taken by date, as it always does.
TOKEN_BUDGETS = (1000, 2000, 4000, 8000)
HEADLINE_BUDGET = 4000
TOKENIZER = "o200k_base"
HARNESS_MEMORY_LIMIT = 200  # the harness's own cap on memories in the LoCoMo answer prompt
SHIPPED_MIN_SIMILARITY = 0.20  # upii's default rag_min_similarity
UPII_ROWS = {"no-threshold": "upii: no threshold", "shipped": "upii: shipped (0.20)",
             "tuned": "upii: tuned"}
# Pre-registered split (Maddy, 16 Dec 2026): the upii threshold is tuned on the dev
# conversations only, and reported rows come from the test conversations. A run covers one
# side, never both; the tuned row runs on test only.
DEV_CONVERSATIONS = (0, 1, 2)
TEST_CONVERSATIONS = (3, 4, 5, 6, 7, 8, 9)
SPLIT_LABELS = {"dev": "dev (conversations 0-2): development set, not a test result",
                "test": "test (conversations 3-9)",
                "pre-flight": "pre-flight slice on dev conversations: a cost check, not reported"}
LOG = logging.getLogger("bench.memory")

# OpenAI list prices, USD per 1M tokens (input, output), checked 2026-11-24. A paid model that is
# not listed here is refused, so the spend guard never runs blind.
PRICES_PER_M = {"gpt-4o-mini": (0.15, 0.60)}
DEFAULT_MAX_SPEND_USD = 15.0
# Per-backend default caps (Maddy, 16 Dec 2026): the Mem0 run counts its extraction calls
# too, so it gets US$24; every other backend keeps DEFAULT_MAX_SPEND_USD.
BACKEND_MAX_SPEND_USD = {"mem0_oss": 24.0}


def default_cap(backend: str) -> float:
    """Default spend cap (USD) for *backend*: US$24 for mem0_oss, US$15 for all others."""
    return BACKEND_MAX_SPEND_USD.get(backend, DEFAULT_MAX_SPEND_USD)


class BudgetExceeded(BaseException):
    """Spend cap reached. A BaseException, so the harness's ``except Exception`` retry loop
    cannot swallow it: the run stops at once."""


def price_for(model: str):
    """Return (price_per_1M_input, price_per_1M_output) for *model*, or None if unlisted.

    Matches by exact name or prefix (e.g. ``"gpt-4o-mini-pro"`` → gpt-4o-mini prices).
    """
    for name, price in PRICES_PER_M.items():
        if model == name or model.startswith(name + "-"):
            return price
    return None


def _empty_extraction() -> dict:
    return {"input_tokens": 0, "output_tokens": 0, "calls": 0, "usd": 0.0}


class Spend:
    """Running cost estimate of paid API calls, kept in ``spend.json`` so ``--resume`` keeps
    counting. Tokens come from each response's ``usage``; cost from PRICES_PER_M.

    Every paid call counts toward the totals and the cap. Mem0's extraction calls (made by
    the mem0 library's own client, from worker threads) are also counted on their own under
    ``extraction``. A lock keeps the counts right when calls finish on several threads."""

    def __init__(self, path: str, cap_usd: float, untracked_usd: float = 0.0,
                 resumed: bool = False):
        self.path, self.cap = path, cap_usd
        self.lock = threading.RLock()
        self.data = {"input_tokens": 0, "output_tokens": 0, "calls": 0, "usd": 0.0,
                     "untracked_usd": 0.0, "cap_usd": cap_usd, "extraction": _empty_extraction()}
        earlier = None
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                earlier = json.load(f)
            self.data.update(earlier)
        self.data.setdefault("extraction", _empty_extraction())
        # cap_usd is the cap in force for this run. Every cap a run of this name was started
        # with is kept, in order, in cap_history: a resumed run adds an entry and never
        # replaces an earlier one. A spend.json written before cap_history existed gives
        # its saved cap as the first entry.
        history = list(self.data.get("cap_history") or [])
        if earlier is not None and not history and "cap_usd" in earlier:
            history.append({"cap_usd": earlier["cap_usd"], "resumed": False, "started": None})
        history.append({"cap_usd": cap_usd, "resumed": bool(resumed),
                        "started": datetime.now(timezone.utc).isoformat(timespec="seconds")})
        self.data["cap_history"] = history
        self.data["cap_usd"] = cap_usd
        if untracked_usd and not self.data.get("untracked_usd"):
            self.data["untracked_usd"] = untracked_usd
        self.save()

    @property
    def usd(self) -> float:
        """Total estimated spend (guarded + untracked) in USD."""
        return self.data["usd"] + self.data["untracked_usd"]

    def check(self) -> None:
        """Raise ``BudgetExceeded`` if total spend has reached or exceeded the cap."""
        with self.lock:
            usd = self.usd
        if usd >= self.cap:
            raise BudgetExceeded(f"estimated spend ${usd:.4f} reached the cap ${self.cap:.2f}")

    def add(self, model: str, input_tokens: int, output_tokens: int, kind: str = "harness") -> None:
        """Record one API call's token usage and estimated cost.

        Parameters
        ----------
        model : str
            Model name; looked up in ``PRICES_PER_M`` for pricing.
        input_tokens : int
            Number of prompt/input tokens.
        output_tokens : int
            Number of completion/output tokens.
        kind : str
            Either ``"harness"`` (benchmark calls) or ``"extraction"`` (Mem0 extraction).
        """
        p_in, p_out = price_for(model)
        usd = input_tokens * p_in / 1e6 + output_tokens * p_out / 1e6
        with self.lock:
            buckets = [self.data] + ([self.data["extraction"]] if kind == "extraction" else [])
            for d in buckets:
                d["input_tokens"] += input_tokens
                d["output_tokens"] += output_tokens
                d["calls"] += 1
                d["usd"] += usd
            self.save()

    def save(self) -> None:
        """Atomically write the current spend data to ``self.path`` via a temp file."""
        with self.lock:
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.data, f, indent=2, sort_keys=True)
            os.replace(tmp, self.path)

    def line(self) -> str:
        """A human-readable string of current spend and cap, e.g. ``spend $0.1234 of $15.00``."""
        return f"spend ${self.usd:.4f} of ${self.cap:.2f}"


SPEND: "Spend | None" = None


def call_tokens(resp, kw: dict) -> tuple[int, int]:
    """(input, output) tokens of one chat call: from ``usage``, else a conservative guess."""
    u = getattr(resp, "usage", None)
    if u is None or getattr(u, "prompt_tokens", None) is None:
        n_in = sum(len(str(m.get("content", ""))) for m in kw.get("messages", [])) // 3
        n_out = kw.get("max_tokens") or kw.get("max_completion_tokens") or 4096
        return n_in, n_out
    return u.prompt_tokens, u.completion_tokens or 0


def guard_extraction(create, model: str):
    """Wrap mem0's synchronous ``chat.completions.create`` so the spend guard counts and caps

    Mem0's extraction calls, like the harness's own calls (see ``make_llm``).

    Checks the cap before each call (never starts one over the cap) and after it. The stop
    is ``BudgetExceeded``, a BaseException: mem0 and the backend catch ``Exception`` only, so
    it reaches the run and stops it.

    Parameters
    ----------
    create : callable
        The original ``chat.completions.create`` method from mem0's LLM client.
    model : str
        The paid model name; must be in ``PRICES_PER_M`` or an error is raised.

    Returns
    -------
    callable
        A guarded wrapper that counts tokens and spend for every call.
    """
    if price_for(model) is None:
        raise SystemExit(f"no price for {model} in PRICES_PER_M; refusing to call a paid API unguarded")

    def create_guarded(*a, **kw):
        if SPEND is None:
            raise BudgetExceeded("paid Mem0 extraction call without a spend guard")
        SPEND.check()
        resp = create(*a, **kw)
        n_in, n_out = call_tokens(resp, kw)
        SPEND.add(model, n_in, n_out, kind="extraction")
        SPEND.check()
        return resp

    return create_guarded


class AnswerTokens:
    """Prompt tokens of every answer call, as the answering model reported them.

    Accuracy alone does not show what a backend costs, so every report gives the
    context each answer cost beside it. Kept in
    ``answer_tokens.json`` so ``--resume`` keeps earlier questions.
    """

    def __init__(self, path: str | None) -> None:
        self.path = path
        self.tokens: list[int] = []
        if path and os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                self.tokens = list(json.load(f).get("prompt_tokens", []))

    def add(self, prompt_tokens: int) -> None:
        """Record *prompt_tokens* and (if ``self.path`` is set) append to the JSON file."""
        self.tokens.append(int(prompt_tokens))
        if not self.path:
            return
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"prompt_tokens": self.tokens}, f)
        os.replace(tmp, self.path)

    def stats(self) -> dict | None:
        """Compute answer-prompt-token statistics (n, mean, p50, p95) or None if empty."""
        if not self.tokens:
            return None
        t = sorted(self.tokens)
        pick = lambda q: t[min(len(t) - 1, int(q * len(t)))]
        return {"answers": len(t), "mean": round(sum(t) / len(t)), "p50": pick(0.5), "p95": pick(0.95)}


# -- models ---------------------------------------------------------------------
def resolve_url(url: str) -> str:
    """Convert ``'openai'`` to the OpenAI base URL; pass through everything else unchanged."""
    return OPENAI_URL if url == "openai" else url


def is_ollama(url: str) -> bool:
    """True when *url* does not contain ``'api.openai.com'`` (heuristic for Ollama vs OpenAI)."""
    return "api.openai.com" not in url


def ollama_root(url: str) -> str:
    """Strip the ``/v1`` suffix from an Ollama URL; fall back to the URL itself."""
    return url[:-3] if url.rstrip("/").endswith("/v1") else url.rstrip("/")


def _get_json(url: str, timeout: float = 10.0):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.load(r)


def model_info(url: str, model: str) -> dict:
    """Name, endpoint and (for Ollama) the exact build digest and served context."""
    info = {"model": model, "endpoint": url}
    if not is_ollama(url):
        info["provider"] = "openai"
        return info
    info["provider"] = "ollama"
    root = ollama_root(url)
    try:
        info["ollama_version"] = _get_json(f"{root}/api/version").get("version")
        for m in _get_json(f"{root}/api/tags").get("models", []):
            if m.get("name") == model:
                info["digest"] = m.get("digest")
                info["quantization"] = (m.get("details") or {}).get("quantization_level")
        for m in _get_json(f"{root}/api/ps").get("models", []):
            if m.get("name") == model:
                info["context_length"] = m.get("context_length")
    except OSError as e:
        info["error"] = f"could not query Ollama: {e}"
    return info


def make_llm(model: str, url: str, thinking: bool, record: "AnswerTokens | None" = None,
             role: str = "answerer"):
    """The harness's LLMClient, pointed at ``url``; thinking off unless asked for.

    With ``record``, the prompt tokens each call reports are kept (for the answerer).
    ``role`` ("answerer" or "judge") only names the server in the error raised when it
    cannot be reached.
    """
    from benchmarks.common.llm_client import LLMClient

    key = os.environ.get("OPENAI_API_KEY") if not is_ollama(url) else "ollama"
    if not key:
        raise SystemExit("OPENAI_API_KEY is not set (needed for --*-url openai)")
    client = LLMClient(model=model, provider="openai", api_key=key, base_url=url, timeout=600.0)
    if not is_ollama(url):
        if price_for(model) is None:
            raise SystemExit(f"no price for {model} in PRICES_PER_M; refusing to call a paid API unguarded")
        if SPEND is None:
            raise SystemExit("paid endpoint without a spend guard")
        completions = client._client.chat.completions
        paid_create = completions.create

        async def create_guarded(*a, **kw):
            SPEND.check()  # before: never start a call over the cap
            resp = await paid_create(*a, **kw)
            n_in, n_out = call_tokens(resp, kw)  # no usage reported: counted conservatively
            SPEND.add(model, n_in, n_out)
            SPEND.check()  # after: stop as soon as the cap is reached
            return resp

        completions.create = create_guarded
    if is_ollama(url) and not thinking:
        completions = client._client.chat.completions
        create = completions.create

        async def create_no_think(*a, **kw):
            kw.setdefault("reasoning_effort", "none")
            return await create(*a, **kw)

        completions.create = create_no_think
    if record is not None:
        completions = client._client.chat.completions
        counted_create = completions.create

        async def create_counted(*a, **kw):
            resp = await counted_create(*a, **kw)
            u = getattr(resp, "usage", None)
            if u is not None and getattr(u, "prompt_tokens", None) is not None:
                record.add(u.prompt_tokens)
            return resp

        completions.create = create_counted
    ctx = None
    if is_ollama(url):
        # Load the model once so /api/ps reports the context it is served with.
        import openai
        try:
            openai.OpenAI(base_url=url, api_key="ollama").chat.completions.create(
                model=model, messages=[{"role": "user", "content": "ok"}], max_tokens=1,
                reasoning_effort="none")
        except openai.APIConnectionError as e:  # includes timeouts and refused connections
            raise ModelUnreachable(
                f"{role} not reachable at {url}; start a local OpenAI-compatible server "
                f"or set --{role}-url") from e
        ctx = model_info(url, model).get("context_length")
    return strict(client, context_length=ctx)


class ModelCallFailed(RuntimeError):
    """A model call failed after the harness's retries."""


class ModelUnreachable(RuntimeError):
    """The model server could not be reached at all (nothing is listening, or the host is down)."""


def strict(client, context_length: int | None = None):
    """Make a failed call raise instead of returning "" / {}.

    The harness scores an empty answer or an empty judge reply as WRONG, so a
    dropped connection would silently lower the score. Raising stops the run;
    the question is not saved, and ``--resume`` continues from it.
    """
    gen, structured, yes_no = client.generate, client.generate_structured, client.judge_yes_no

    async def generate(*a, **kw):
        user = kw.get("user", a[1] if len(a) > 1 else "")
        if context_length and len(user) / CHARS_PER_TOKEN > context_length - RESERVED_TOKENS:
            # Ollama does not reject an over-long prompt: it truncates or stalls.
            raise ModelCallFailed(
                f"{client.model}: prompt of ~{int(len(user) / CHARS_PER_TOKEN)} tokens does not fit "
                f"the served context of {context_length}; raise OLLAMA_CONTEXT_LENGTH for that "
                "Ollama server, or use smaller --budgets")
        out = await gen(*a, **kw)
        if not out:
            raise ModelCallFailed(f"{client.model}: empty answer after retries")
        return out

    async def generate_structured(*a, **kw):
        out = await structured(*a, **kw)
        if not out:
            raise ModelCallFailed(f"{client.model}: no judge verdict after retries")
        return out

    async def judge_yes_no(prompt):
        ok, raw = await yes_no(prompt)
        if not raw:
            raise ModelCallFailed(f"{client.model}: no judge verdict after retries")
        return ok, raw

    client.generate, client.generate_structured, client.judge_yes_no = generate, generate_structured, judge_yes_no
    return client


# -- environment record ---------------------------------------------------------
def git_commit(path: str) -> str | None:
    """Return the HEAD commit SHA for *path*, or None on failure."""
    try:
        return subprocess.run(["git", "rev-parse", "HEAD"], cwd=path, check=True,
                              capture_output=True, text=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return None


def git_dirty(path: str) -> bool:
    """True if ``src/`` or ``bench/memory/`` has uncommitted/untracked changes in *path*."""
    try:
        out = subprocess.run(["git", "status", "--porcelain", "--", "src", "bench/memory"],
                             cwd=path, check=True, capture_output=True, text=True).stdout
        return bool(out.strip())
    except (OSError, subprocess.CalledProcessError):
        return True


def require_clean_tree() -> None:
    """Refuse to start when src/ or bench/memory/ has uncommitted or untracked changes, so the
    commit recorded in a run's summary is the code that ran. Fails closed: if git cannot say,
    the tree counts as dirty."""
    if git_dirty(REPO):
        raise SystemExit(
            "refusing to start: src/ or bench/memory/ has uncommitted or untracked changes "
            f"(git status --porcelain -- src bench/memory, in {REPO}). Commit them first, so "
            "the run records the commit that actually ran.")


def split_of(conversations) -> str:
    """Return ``'dev'``, ``'test'`` or ``'mixed'`` for a list of LoCoMo conversation indices."""
    ids = {int(c) for c in conversations}
    if ids and ids <= set(DEV_CONVERSATIONS):
        return "dev"
    if ids and ids <= set(TEST_CONVERSATIONS):
        return "test"
    return "mixed"


def package_versions() -> dict:
    """Return a mapping of installed package name → version for key benchmark dependencies.

    Checks openai, aiohttp, pydantic, tiktoken, mem0ai, qdrant-client,
    sentence-transformers, torch, lancedb, and numpy.
    """
    out = {}


# -- context budgets and cells --------------------------------------------------------
_ENCODER = None


def token_counter():
    """Create a ``len(text)`` → token-count function using tiktoken with the benchmark's tokenizer.

    The encoder is loaded once (global cache) and reused for every backend's memory blocks.
    """
    global _ENCODER
    if _ENCODER is None:
        import tiktoken
        _ENCODER = tiktoken.get_encoding(TOKENIZER)
    enc = _ENCODER
    return lambda text: len(enc.encode(text, disallowed_special=()))


# -- context budgets and cells --------------------------------------------------------


def token_counter():
    """Token count with the one tokenizer used for every backend's memory block."""
    global _ENCODER
    if _ENCODER is None:
        import tiktoken
        _ENCODER = tiktoken.get_encoding(TOKENIZER)
    enc = _ENCODER
    return lambda text: len(enc.encode(text, disallowed_special=()))


def select_within_budget(available: int, budget: int, tokens_of) -> int:
    """How many results, taken in rank order, fit in ``budget`` tokens.

    ``tokens_of(k)`` is the token count of the memory block built from the first ``k``
    results. Walks forward from 0 and stops at the first result that does not fit, even if
    a later, shorter one would. Makes no assumption that counts grow with ``k``.
    """
    k = 0
    while k < available and tokens_of(k + 1) <= budget:
        k += 1
    return k


def cell_size(label: str, available: int, harness_limit: int | None = HARNESS_MEMORY_LIMIT,
              tokens_of=None) -> int:
    """Number of top-ranked results the answer prompt gets for one result cell."""
    if label == "all":
        return available
    if label == "no_context":
        return 0
    if label.startswith("original_top_"):
        n = int(label.rsplit("_", 1)[1])
        return min(n, available, harness_limit) if harness_limit else min(n, available)
    if label.startswith("budget_"):
        return select_within_budget(available, int(label.rsplit("_", 1)[1]), tokens_of)
    raise ValueError(f"unknown cell {label!r}")


_SENTINEL = "\x00MEMORIES\x00"


def _block_fn(render, template_with_sentinel: str):
    """``items -> memory block``: the part of the harness's answer prompt that holds the
    memories, cut out of the prompt the harness renders."""
    prefix, suffix = template_with_sentinel.split(_SENTINEL)

    def block(items):
        prompt = render(items)
        return prompt[len(prefix): len(prompt) - len(suffix)]
    return block


def locomo_block_fn(question: str, reference_date: str | None):
    """Return a ``(items) -> memory block`` function for the LoCoMo answer prompt."""
    from benchmarks.locomo import prompts as P
    render = lambda items: P.get_answer_generation_prompt(question, items,
                                                          reference_date=reference_date,
                                                          user_profile=None)
    template = P.ANSWER_GENERATION_PROMPT.format(memories=_SENTINEL, question=question,
                                                 reference_date=reference_date or "2023")
    return _block_fn(render, template)


def longmemeval_block_fn(question: str, question_date_human: str):
    """Return a ``(items) -> memory block`` function for the LongMemEval answer prompt."""
    from benchmarks.longmemeval import prompts as MP
    render = lambda items: MP.get_answer_generation_prompt(
        question=question, search_results=sorted(items, key=lambda x: x.get("created_at") or ""),
        question_date=question_date_human, user_profile=None)
    template = MP.ANSWER_GENERATION_PROMPT.format(memories=_SENTINEL, question_date=question_date_human,
                                                  question=question)
    return _block_fn(render, template)


class _Retrieved:
    """Hands the harness the results already retrieved (and timed) for this question."""

    def __init__(self, results):
        self.results = results

    async def search(self, *_a, **_kw):
        return list(self.results)


class CallTimer:
    """Wall time of each answer call, in milliseconds."""

    def __init__(self, client) -> None:
        self.last_ms: float | None = None
        inner = client.generate

        async def generate(*a, **kw):
            t0 = time.monotonic()
            try:
                return await inner(*a, **kw)
            finally:
                self.last_ms = round((time.monotonic() - t0) * 1000, 1)

        client.generate = generate

    def take(self) -> float | None:
        ms, self.last_ms = self.last_ms, None
        return ms


def prepare_store(backend, user_id: str) -> float:
    """Build the backend's store for ``user_id`` before any search is timed; seconds taken."""
    t0 = time.monotonic()
    prep = getattr(backend, "prepare", None)
    if prep is not None:
        prep(user_id)
    return round(time.monotonic() - t0, 3)


async def _timed_search(backend, question: str, user_id: str, top_k: int):
    from benchmarks.common.mem0_client import format_search_results
    t0 = time.monotonic()
    raw = await backend.search(question, user_id, top_k=top_k)
    ms = round((time.monotonic() - t0) * 1000, 1)
    formatted, _ = format_search_results(raw)
    return raw, formatted, ms


async def _cells(args, formatted, block, ask, timer, tokens, count, harness_limit):
    """Answer and judge one question once per cell; returns (first harness result, cells)."""
    from benchmarks.common.utils import cutoff_label

    tokens_of = lambda k: count(block(formatted[:k]))
    first, cells = None, {}
    for label in args.cells:
        n = cell_size(label, len(formatted), harness_limit=harness_limit, tokens_of=tokens_of)
        before = len(tokens.tokens)
        r = await ask(n)
        cell = r["cutoff_results"][cutoff_label(n)]
        cell["memory_tokens"] = tokens_of(n) if n else 0
        cell["answer_ms"] = timer.take()
        cell["answer_prompt_tokens"] = tokens.tokens[before] if len(tokens.tokens) > before else None
        cells[label] = cell
        first = first or r
    return first, cells


async def locomo_question(L, args, qa, qi, ci, user_id, backend, answerer, judge, ref_date,
                          timer, tokens, count=None) -> dict:
    """One LoCoMo question: one timed search, then the harness's own answer and judge code
    once per cell, each with its own slice of the same ranked results."""
    count = count or token_counter()
    raw, formatted, ms = await _timed_search(backend, qa["question"], user_id, args.top_k)
    retrieved = _Retrieved(raw)

    async def ask(n):
        return await L.process_question(
            qa=qa, qa_idx=qi, conv_idx=ci, user_id=user_id, mem0=retrieved, answerer=answerer,
            judge_llm=judge, cutoffs=[n], top_k=args.top_k, reference_date_human=ref_date,
            user_profile=None, evidence_lookup=None, predict_only=False, logger=LOG)

    r, cells = await _cells(args, formatted, locomo_block_fn(qa["question"], ref_date), ask, timer,
                            tokens, count, getattr(args, "harness_memory_limit", HARNESS_MEMORY_LIMIT))
    r["cutoff_results"] = cells
    r["retrieval"]["search_latency_ms"] = ms
    r["retrieval_ms"] = ms
    return r


async def longmemeval_question(M, args, q, user_id, backend, answerer, judge, timer, tokens,
                               count=None) -> dict:
    """One LongMemEval question: one timed search, then the harness's own answer and judge code."""
    count = count or token_counter()
    raw, formatted, ms = await _timed_search(backend, q["question"], user_id, args.top_k)
    qdate = M.parse_longmemeval_date_human(q["question_date"]) if q.get("question_date") else ""

    async def ask(n):
        return await M.process_question_answerer(
            question=q, user_id=user_id, mem0=None, answerer=answerer, judge_llm=judge,
            cutoffs=[n], top_k=args.top_k, user_profile=None, predict_only=False, logger=LOG,
            existing_search_results=formatted)

    r, cells = await _cells(args, formatted, longmemeval_block_fn(q["question"], qdate), ask, timer,
                            tokens, count, None)
    r["cutoff_results"] = cells
    r["retrieval"]["search_latency_ms"] = ms
    r["retrieval_ms"] = ms
    return r


def _progress(r: dict) -> str:
    return " ".join(f"{k}={v['judgment']}" for k, v in r["cutoff_results"].items())


# -- LoCoMo -----------------------------------------------------------------------
async def run_locomo(args, backend, answerer, judge, raw_dir: str, run_id: str,
                     timer, tokens, store_build: list) -> list[dict]:
    """Run one LoCoMo benchmark configuration over the configured conversations.

    Returns a list of per-question result dicts written to raw/.
    """
    from benchmarks.common.utils import GracefulShutdown, save_result_json
    from benchmarks.locomo import prompts as P
    from benchmarks.locomo import run as L

    # A token budget can hold more memories than the harness's own prompt cap; the cap is
    # lifted, and the original-cutoff cell applies it itself (see cell_size).
    args.harness_memory_limit = P.ANSWERER_MEMORY_LIMIT if P.ANSWERER_MEMORY_LIMIT != UNLIMITED \
        else HARNESS_MEMORY_LIMIT
    P.ANSWERER_MEMORY_LIMIT = UNLIMITED
    dataset = L.load_dataset(args.dataset_path)
    categories = [int(c) for c in args.categories.split(",")]
    conv_indices = [int(c) for c in args.conversations.split(",")]
    shutdown = GracefulShutdown()
    results: list[dict] = []

    with shutdown:
        for ci in conv_indices:
            entry = dataset[ci]
            # Backends live in memory, so ingest every run: the harness's ingest
            # checkpoints go to a throwaway folder, never to raw/.
            ok, user_id, _ = await L.ingest_conversation(ci, entry, backend, LOG, run_id, args.name,
                                                         tempfile.mkdtemp(), shutdown, debug=False)
            if not ok:
                LOG.warning("ingest reported failures for conversation %d", ci)
            store_build.append(prepare_store(backend, user_id))
            sessions = L.get_sorted_sessions(entry["conversation"])
            ref_date = sessions[-1][1] if sessions else None
            qs = [(qi, qa) for qi, qa in enumerate(entry.get("qa", []))
                  if qa.get("category") in categories]
            if args.max_questions is not None:
                qs = qs[: args.max_questions]
            for n, (qi, qa) in enumerate(qs, 1):
                if shutdown.requested:
                    break
                path = os.path.join(raw_dir, f"conv{ci}_q{qi}.json")
                if os.path.exists(path):
                    with open(path) as f:
                        results.append(json.load(f))
                    continue
                t0 = time.monotonic()
                r = await locomo_question(L, args, qa, qi, ci, user_id, backend, answerer, judge,
                                          ref_date, timer, tokens)
                r["elapsed_s"] = round(time.monotonic() - t0, 2)
                save_result_json(path, r)
                results.append(r)
                print(f"conv {ci} q {n}/{len(qs)} {r['elapsed_s']}s {_progress(r)}"
                      + (f" | {SPEND.line()}" if SPEND else ""), flush=True)
            await backend.delete_user(user_id)
    return results


# -- LongMemEval -------------------------------------------------------------------
async def run_longmemeval(args, backend, answerer, judge, raw_dir: str, run_id: str,
                          timer, tokens, store_build: list) -> list[dict]:
    """Run one LongMemEval benchmark configuration over the configured questions.

    Returns a list of per-question result dicts written to raw/.
    """
    from benchmarks.common.utils import GracefulShutdown, save_result_json
    from benchmarks.longmemeval import run as M

    questions = M.load_dataset(args.dataset_path)
    if args.max_questions is not None:
        questions = M.sample_questions_stratified(questions, per_type=max(1, args.max_questions // 6))
        questions = questions[: args.max_questions]
    shutdown = GracefulShutdown()
    results = []
    with shutdown:
        for n, q in enumerate(questions, 1):
            if shutdown.requested:
                break
            path = os.path.join(raw_dir, f"{q['question_id']}.json")
            if os.path.exists(path):
                with open(path) as f:
                    results.append(json.load(f))
                continue
            ok, user_id, _ = await M.ingest_question(q, backend, LOG, run_id, tempfile.mkdtemp(),
                                                     shutdown, debug=False)
            store_build.append(prepare_store(backend, user_id))
            t0 = time.monotonic()
            r = await longmemeval_question(M, args, q, user_id, backend, answerer, judge, timer, tokens)
            r["elapsed_s"] = round(time.monotonic() - t0, 2)
            save_result_json(path, r)
            results.append(r)
            await backend.delete_user(user_id)
            print(f"q {n}/{len(questions)} {r['elapsed_s']}s {_progress(r)}"
                  + (f" | {SPEND.line()}" if SPEND else ""), flush=True)
    return results


def cell_metrics(benchmark: str, results: list[dict], cells: list[str]) -> dict:
    """The harness's own metrics, computed once per cell."""
    if benchmark == "locomo":
        from benchmarks.locomo.run import compute_locomo_metrics as compute
    else:
        from benchmarks.longmemeval.run import compute_longmemeval_metrics as compute
    out = {}
    for label in cells:
        one = [dict(r, cutoff_results={"top_1": (r.get("cutoff_results") or {}).get(label, {})})
               for r in results]
        out[label] = compute(one, [1])["top_1"]
    return out


# -- latency and load -----------------------------------------------------------------
def percentiles(values) -> dict | None:
    """Compute p50, p95 and mean of *values*, returning ``None`` when empty."""
    v = sorted(x for x in values if x is not None)
    if not v:
        return None
    pick = lambda q: v[min(len(v) - 1, int(q * len(v)))]
    return {"n": len(v), "p50": pick(0.5), "p95": pick(0.95), "mean": round(sum(v) / len(v), 1)}


def load_average() -> list[float] | None:
    """1, 5 and 15 minute load average (None where the platform has none)."""
    try:
        return [round(float(x), 2) for x in os.getloadavg()]
    except (AttributeError, OSError):
        return None


def latency_summary(results: list[dict], store_build: list) -> dict:
    """Aggregate retrieval, answer-call and store-build latencies as percentile dicts."""
    cells = [c for r in results for c in (r.get("cutoff_results") or {}).values()]
    return {"retrieval_ms": percentiles(r.get("retrieval_ms") for r in results),
            "answer_call_ms": percentiles(c.get("answer_ms") for c in cells),
            "store_build_s": percentiles(store_build)}


def cell_summary(results: list[dict], cells: list[str]) -> dict:
    """Compute answer-prompt-token, memory-token and memory-count stats per cell label."""
    out = {}
    for label in cells:
        cs = [(r.get("cutoff_results") or {}).get(label) or {} for r in results]
        out[label] = {"answer_prompt_tokens": percentiles(c.get("answer_prompt_tokens") for c in cs),
                      "memory_tokens": percentiles(c.get("memory_tokens") for c in cs),
                      "memories": percentiles(c.get("memories_evaluated") for c in cs),
                      "answer_ms": percentiles(c.get("answer_ms") for c in cs)}
    return out


# -- report -----------------------------------------------------------------------------
def overall_score(metrics: dict) -> dict:
    """label -> overall accuracy, whatever key the harness used for it."""
    out = {}
    for label, m in metrics.items():
        if not isinstance(m, dict):
            continue
        for key in ("overall", "overall_accuracy", "accuracy", "j_score", "score"):
            v = m.get(key)
            if isinstance(v, dict):
                v = v.get("accuracy", v.get("score", v.get("mean")))
            if isinstance(v, (int, float)):
                out[label] = v
                break
    return out


def _p(d: dict | None, unit: str = "") -> str:
    return f"p50 {d['p50']:,}{unit}, p95 {d['p95']:,}{unit} (n {d['n']})" if d else "not recorded"


def _cap_entry(e: dict) -> str:
    when = "start" if not e.get("resumed") else "resumed"
    at = f" {e['started']}" if e.get("started") else ""
    return f"${e['cap_usd']:.2f} ({when}{at})"


def run_history_lines(s: dict) -> list:
    """REPORT.md lines saying whether the run was resumed, and every spend cap it ran under."""
    lines = [("- **Resumed run:** this report was written by a run started with `--resume`; "
              "results saved in raw/ by earlier runs of this name are included")
             if s.get("resumed") else "- Resumed run: no (started fresh)"]
    hist = (s.get("spend") or {}).get("cap_history") or []
    if hist:
        lines.append("- Spend cap history (oldest first): " + "; ".join(_cap_entry(e) for e in hist))
    return lines


def split_line(s: dict) -> str:
    """A single-line description of the dev/test split used for this run."""
    if s.get("benchmark") != "locomo":
        return "Split: none (the pre-registered split is for LoCoMo)."
    return f"Split: {SPLIT_LABELS.get(s.get('split'), 'not recorded')}."


def write_report(out_dir: str, summary: dict) -> str:
    """Write REPORT.md and summary.json to *out_dir*; return the REPORT path."""
    with open(os.path.join(out_dir, "summary.json"), "w", encoding="utf-8") as f:
        json.dump(summary, f, indent=2, sort_keys=True)
        f.write("\n")
    s = summary
    lat = s.get("latency") or {}
    lines = [
        f"# Memory benchmark: {s['benchmark']} / {s['configuration']} ({s['name']})",
        "",
        "LoCoMo is licensed CC BY-NC 4.0 (non-commercial use; see METHOD.md, Licences)."
        if s["benchmark"] == "locomo" else "Licence of this dataset: see METHOD.md, Licences.",
        "",
        f"Generated by `{s['command']}`.",
        "",
        split_line(s),
        "",
        "## Result",
        "",
        "| Cell | Overall accuracy | Prompt tokens per answer (mean) | Memories shown (mean) |",
        "|---|---|---|---|",
    ]
    for label in s["cells"]:
        v = s["overall"].get(label)
        c = (s.get("cell_stats") or {}).get(label) or {}
        tok = (c.get("answer_prompt_tokens") or {}).get("mean", "n/a")
        mem = (c.get("memories") or {}).get("mean", "n/a")
        acc = "n/a" if v is None else (f"{v:.3f}" if isinstance(v, float) and v <= 1 else f"{v}")
        lines.append(f"| {label} | {acc} | {tok} | {mem} |")
    lines += [
        "",
        f"- Configuration: {s['configuration']}; cells {', '.join(s['cells'])}",
        f"- Context budgets: {s['budgets']} tokens of the memory block ({s['tokenizer']}), "
        f"headline {s['headline_budget']}; this run: {s['budgets_run'] or 'none (unbudgeted cell)'}",
        f"- Mem0 original-cutoff cell: {s['mem0_original_cutoff'] if s['mem0_original_cutoff'] else 'not in this run'}",
        f"- Questions scored: {s['questions']} (categories {s.get('categories', 'n/a')})",
        f"- Conversations / questions in scope: {s.get('scope')}",
        f"- Retrieval time per question (store built before timing): {_p(lat.get('retrieval_ms'), ' ms')}",
        f"- Answer-call time per call: {_p(lat.get('answer_call_ms'), ' ms')}",
        f"- Store build per conversation (not timed as retrieval): {_p(lat.get('store_build_s'), ' s')}",
        f"- Load average (1, 5, 15 min) at start {s['load_average']['start']}, at end {s['load_average']['end']}",
        f"- Mean seconds per question (all cells: answer + judge): {s['mean_seconds_per_question']}",
        (f"- Answer context (prompt tokens per answer, as the answerer reported): mean "
         f"{s['answer_prompt_tokens']['mean']:,}, p50 {s['answer_prompt_tokens']['p50']:,}, "
         f"p95 {s['answer_prompt_tokens']['p95']:,} over {s['answer_prompt_tokens']['answers']} answer calls"
         if s.get("answer_prompt_tokens") else "- Answer context: not recorded"),
        f"- Wall time: {s['wall_seconds']} s",
        "",
        "## Settings",
        "",
        f"- Answerer: `{s['answerer']['model']}` via {s['answerer']['provider']}"
        f" (digest `{s['answerer'].get('digest', 'n/a')}`, context {s['answerer'].get('context_length', 'n/a')})",
        f"- Judge: `{s['judge']['model']}` via {s['judge']['provider']}"
        f" (digest `{s['judge'].get('digest', 'n/a')}`, context {s['judge'].get('context_length', 'n/a')})",
        f"- Thinking: {'on' if s['thinking'] else 'off'} for Ollama models; temperature 0",
        (f"- Paid API spend (estimated from list prices): ${s['spend']['total_usd']:.4f} "
         f"({s['spend']['input_tokens']:,} input and {s['spend']['output_tokens']:,} output tokens, "
         f"{s['spend']['calls']} calls; cap ${s['spend']['cap_usd']:.2f})" if s.get("spend") else
         "- Paid API spend: none (local models only)"),
        f"- Top-k {s['top_k']}; upii threshold {s.get('upii_min_similarity')}",
        f"- Harness `{s['harness_commit']}`; dataset sha256 `{s['dataset_sha256']}`",
        f"- upii commit `{s['upii_commit']}`{' (with local changes)' if s['upii_dirty'] else ''}",
        f"- Python {s['python']}, {s['platform']}; packages {s['packages']}",
        f"- Started {s['started']}, finished {s['finished']}",
        *run_history_lines(s),
        "",
        "## Metrics (harness output, per cell)",
        "",
        "```json",
        json.dumps(s["metrics"], indent=2, sort_keys=True),
        "```",
        "",
    ]
    path = os.path.join(out_dir, "REPORT.md")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    return path


# -- arguments ------------------------------------------------------------------------
def parse_args(argv=None):
    """Parse and validate CLI arguments; return an argparse.Namespace with defaults filled in."""
    argv = list(sys.argv[1:] if argv is None else argv)
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--benchmark", choices=["locomo", "longmemeval"], default="locomo")
    ap.add_argument("--backend", choices=BACKENDS, default="full_history")
    ap.add_argument("--name", required=True, help="results folder name under bench/memory/results/")
    ap.add_argument("--answerer-model", default=DEFAULT_ANSWERER)
    ap.add_argument("--answerer-url", default=os.environ.get(ANSWERER_URL_ENV) or DEFAULT_ANSWERER_URL,
                    help=f"OpenAI-compatible /v1 URL, or 'openai' (default: ${ANSWERER_URL_ENV}, else {DEFAULT_ANSWERER_URL})")
    ap.add_argument("--judge-model", default=DEFAULT_JUDGE)
    ap.add_argument("--judge-url", default=DEFAULT_JUDGE_URL, help="OpenAI-compatible /v1 URL, or 'openai'")
    ap.add_argument("--thinking", action="store_true", help="leave Ollama model thinking on (default off)")
    ap.add_argument("--conversations", default=None,
                    help="LoCoMo conversation indices (default all ten; 0 with --slice)")
    ap.add_argument("--categories", default="1,2,3,4", help="LoCoMo categories (5 = adversarial, excluded as in the harness)")
    ap.add_argument("--max-questions", type=int, default=None, help="per conversation (LoCoMo) or total (LongMemEval)")
    ap.add_argument("--top-k", type=int, default=200)
    ap.add_argument("--budgets", default=None,
                    help="token budgets of the memory block, comma-separated "
                         f"(default {','.join(map(str, TOKEN_BUDGETS))}; not used by full_history and no_context)")
    ap.add_argument("--mem0-original-cutoff", type=int, default=None,
                    help="mem0_oss: also answer at this item cutoff of the harness (required for mem0_oss)")
    ap.add_argument("--mem0-llm", default=None,
                    help=f"extraction model for mem0_oss (default {MEM0_LOCAL_MODEL} on Ollama, "
                         f"{MEM0_OPENAI_MODEL} with --mem0-llm-url openai)")
    ap.add_argument("--mem0-llm-url", choices=["ollama", "openai"], default="ollama",
                    help="mem0_oss extraction: this machine's Ollama (default) or OpenAI (paid, "
                         "counted by the spend guard; LoCoMo only)")
    ap.add_argument("--upii-row", choices=sorted(UPII_ROWS), default="no-threshold",
                    help="upii: no-threshold, shipped (threshold 0.20, headline budget only) or tuned")
    ap.add_argument("--upii-min-similarity", type=float, default=None, help="upii --upii-row tuned: the tuned threshold")
    ap.add_argument("--slice", action="store_true",
                    help="pre-flight slice: one conversation for every configuration, under --max-spend-usd")
    ap.add_argument("--upii-tuned-min-similarity", type=float, default=None,
                    help="--slice: the tuned upii threshold (the tuned row is left out without it)")
    ap.add_argument("--resume", action="store_true", help="keep raw/ results of an earlier run with this name")
    # Set by --slice for its own runs only: allows the tuned row on the slice's dev conversation,
    # and labels every slice run "pre-flight, not reported".
    ap.add_argument("--preflight", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--max-spend-usd", type=float, default=None,
                    help=f"stop when the estimated paid-API spend reaches this (default {DEFAULT_MAX_SPEND_USD:g}; "
                         "required with --slice, where it caps the whole slice)")
    ap.add_argument("--untracked-spend-usd", type=float, default=0.0,
                    help="only for resuming a run whose spend.json predates a guarded call path: "
                         "spend made outside the guard, counted toward the cap. Mem0 extraction "
                         "calls are counted by the guard and need no entry here")
    args = ap.parse_args(argv)
    args.argv = argv
    args.answerer_url = resolve_url(args.answerer_url)
    args.judge_url = resolve_url(args.judge_url)
    if args.mem0_llm is None:
        args.mem0_llm = MEM0_OPENAI_MODEL if args.mem0_llm_url == "openai" else MEM0_LOCAL_MODEL
    # Data rule (T-091): only LoCoMo text goes to OpenAI; LongMemEval stays on local models.
    paid = [u for u in (args.answerer_url, args.judge_url) if not is_ollama(u)]
    if args.benchmark == "longmemeval" and (paid or args.mem0_llm_url == "openai"):
        ap.error("LongMemEval runs on local models only: no OpenAI answerer, judge or Mem0 extraction")

    if args.slice:
        if args.benchmark != "locomo":
            ap.error("--slice runs LoCoMo only")
        if args.max_spend_usd is None:
            ap.error("--slice needs --max-spend-usd: the cap for the whole slice")
        if args.mem0_original_cutoff is None:
            ap.error("--slice needs --mem0-original-cutoff (the Mem0 cell at the harness's original cutoff)")
        if args.conversations is None:
            args.conversations = "0"
        if split_of(args.conversations.split(",")) != "dev":
            ap.error("--slice runs on dev conversations (0-2) only, so the pre-flight never "
                     "touches the test conversations")
        return args
    if args.max_spend_usd is None:
        args.max_spend_usd = default_cap(args.backend)
    if args.conversations is None:
        args.conversations = ",".join(map(str, TEST_CONVERSATIONS))
    args.split = None
    if args.benchmark == "locomo":
        args.split = split_of(args.conversations.split(","))
        if args.split == "mixed":
            ap.error("--conversations must be all dev (0-2) or all test (3-9): a run covers one "
                     "side of the pre-registered split, never both")
        if args.preflight:
            if args.split != "dev":
                ap.error("--preflight is for the slice's dev conversations only")
            args.split = "pre-flight"
    elif args.preflight:
        ap.error("--preflight is for LoCoMo slice runs only")

    budgets = [int(b) for b in (args.budgets or ",".join(map(str, TOKEN_BUDGETS))).split(",") if b.strip()]
    if args.backend == "mem0_oss" and args.mem0_original_cutoff is None:
        ap.error("mem0_oss needs --mem0-original-cutoff: the harness's original item cutoff "
                 "for the one cell comparable with the paper")
    if args.backend != "mem0_oss" and args.mem0_original_cutoff is not None:
        ap.error("--mem0-original-cutoff is for --backend mem0_oss only")
    if args.backend != "mem0_oss" and args.mem0_llm_url != "ollama":
        ap.error("--mem0-llm-url is for --backend mem0_oss only")
    if args.backend != "upii" and (args.upii_row != "no-threshold" or args.upii_min_similarity is not None):
        ap.error("--upii-row and --upii-min-similarity are for --backend upii only")
    args.configuration = args.backend
    if args.backend == "upii":
        args.configuration = UPII_ROWS[args.upii_row]
        if args.upii_row == "no-threshold" and args.upii_min_similarity is not None:
            ap.error("the 'no threshold' row takes no --upii-min-similarity; use --upii-row tuned")
        if args.upii_row == "tuned" and args.upii_min_similarity is None:
            ap.error("--upii-row tuned needs --upii-min-similarity")
        if args.upii_row == "tuned" and args.benchmark == "locomo" and args.split == "dev":
            ap.error("the tuned row runs on test conversations (3-9) only: its threshold was "
                     "chosen on the dev conversations")
        if args.upii_row == "shipped":
            if args.upii_min_similarity not in (None, SHIPPED_MIN_SIMILARITY) or args.budgets:
                ap.error("the shipped row runs threshold 0.20 at the headline budget only")
            args.upii_min_similarity = SHIPPED_MIN_SIMILARITY
            budgets = [HEADLINE_BUDGET]

    if args.backend == "full_history":
        args.budget_list, args.cells = [], ["all"]
    elif args.backend == "no_context":
        args.budget_list, args.cells = [], ["no_context"]
    else:
        args.budget_list = budgets
        args.cells = [f"budget_{b}" for b in budgets]
        if args.backend == "mem0_oss":
            args.cells.append(f"original_top_{args.mem0_original_cutoff}")
    return args


def run_settings(args) -> dict:
    """What this run compared, as recorded in every run's summary."""
    return {"configuration": args.configuration, "cells": list(args.cells),
            "budgets": list(TOKEN_BUDGETS), "headline_budget": HEADLINE_BUDGET,
            "budgets_run": list(args.budget_list), "tokenizer": TOKENIZER,
            "mem0_original_cutoff": args.mem0_original_cutoff,
            "mem0_llm": args.mem0_llm if args.backend == "mem0_oss" else None,
            "mem0_llm_url": args.mem0_llm_url if args.backend == "mem0_oss" else None,
            "upii_row": UPII_ROWS[args.upii_row] if args.backend == "upii" else None,
            "upii_min_similarity": args.upii_min_similarity if args.backend == "upii" else None,
            "harness_memory_limit": getattr(args, "harness_memory_limit", None),
            "split": getattr(args, "split", None),
            "conversations": ([int(c) for c in args.conversations.split(",")]
                              if args.benchmark == "locomo" else None)}


# -- pre-flight slice ------------------------------------------------------------------
def slice_plan(args) -> list[tuple[str, list[str]]]:
    """(folder, run.py arguments) for every configuration, one conversation each."""
    base = ["--benchmark", "locomo", "--conversations", args.conversations, "--preflight",
            "--answerer-model", args.answerer_model, "--answerer-url", args.answerer_url,
            "--judge-model", args.judge_model, "--judge-url", args.judge_url,
            "--categories", args.categories, "--top-k", str(args.top_k)]
    if args.thinking:
        base.append("--thinking")
    if args.max_questions is not None:
        base += ["--max-questions", str(args.max_questions)]
    if args.resume:
        base.append("--resume")
    configs = [("full_history", ["--backend", "full_history"]),
               ("no_context", ["--backend", "no_context"]),
               ("vector", ["--backend", "vector"]),
               ("mem0_oss", ["--backend", "mem0_oss", "--mem0-original-cutoff", str(args.mem0_original_cutoff),
                             "--mem0-llm", args.mem0_llm, "--mem0-llm-url", args.mem0_llm_url]),
               ("upii-no-threshold", ["--backend", "upii"]),
               ("upii-shipped", ["--backend", "upii", "--upii-row", "shipped"])]
    if args.upii_tuned_min_similarity is not None:
        configs.append(("upii-tuned", ["--backend", "upii", "--upii-row", "tuned",
                                       "--upii-min-similarity", str(args.upii_tuned_min_similarity)]))
    return [(slug, base + extra + ["--name", f"{args.name}/{slug}"]) for slug, extra in configs]


def slice_spend(root: str, slugs: list[str]) -> dict:
    """Estimated spend of each configuration, from its spend.json (0 when it made no paid call)."""
    out = {}
    for slug in slugs:
        path = os.path.join(root, slug, "spend.json")
        usd = 0.0
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                d = json.load(f)
            usd = float(d.get("usd", 0.0)) + float(d.get("untracked_usd", 0.0))
        out[slug] = round(usd, 4)
    return out


def remaining_cap(cap: float, spend: dict) -> float:
    """Remaining budget: *cap* minus the sum of all configuration spends."""
    return round(cap - sum(spend.values()), 4)


def slice_cap(slug: str, left: float) -> float:
    """Cap for one configuration of the slice: what is left of the slice's cap, and never more
    than that backend's own cap (US$24 for Mem0, US$15 for the others). Proposal pending
    Maddy's answer on whether the slice should cap Mem0's share on its own."""
    backend = "mem0_oss" if slug == "mem0_oss" else slug.split("-")[0]
    return round(min(left, default_cap(backend)), 4)


def print_slice_spend(spend: dict, cap: float) -> None:
    """Print per-configuration estimated spend and the total against the slice cap."""
    print("slice spend per configuration (estimated from list prices):")
    for slug, usd in spend.items():
        print(f"  {slug:<20} ${usd:.4f}")
    print(f"slice spend ${sum(spend.values()):.4f} of ${cap:.2f}", flush=True)


async def run_slice(args) -> dict:
    """Run the pre-flight slice: one conversation for every configuration under *args.max_spend_usd*."""
    require_clean_tree()
    root = os.path.join(HERE, "results", args.name)
    plan = slice_plan(args)
    done, stopped = [], None
    try:
        for slug, argv in plan:
            left = remaining_cap(args.max_spend_usd, slice_spend(root, done + [slug]))
            if left <= 0:
                stopped = f"slice cap reached before {slug}"
                break
            print(f"== slice: {slug} (cap left ${left:.4f})", flush=True)
            await amain(parse_args(argv + ["--max-spend-usd", f"{slice_cap(slug, left):.4f}"]))
            done.append(slug)
    except BudgetExceeded as e:
        stopped = f"{slug}: {e}"
        done.append(slug)
        raise
    finally:
        spend = slice_spend(root, [s for s, _ in plan if os.path.isdir(os.path.join(root, s))])
        print_slice_spend(spend, args.max_spend_usd)
        os.makedirs(root, exist_ok=True)
        with open(os.path.join(root, "slice.json"), "w", encoding="utf-8") as f:
            json.dump({"configurations": [s for s, _ in plan], "finished": done, "stopped": stopped,
                       "spend_usd": spend, "cap_usd": args.max_spend_usd,
                       "left_out": [] if args.upii_tuned_min_similarity is not None else ["upii-tuned"]},
                      f, indent=2)
    return spend


# -- main -------------------------------------------------------------------------------
async def amain(args) -> dict:
    """Run one benchmark configuration end-to-end and return the summary dict."""
    require_clean_tree()
    lock = fetch.load_lock()
    harness_dir = fetch.HARNESS_DIR
    if fetch.harness_commit(harness_dir) != lock["harness"]["commit"]:
        raise SystemExit("pinned harness not fetched; run: python bench/memory/fetch.py")
    if harness_dir not in sys.path:
        sys.path.insert(0, harness_dir)
    args.dataset_path = fetch.verify_dataset(args.benchmark, lock)

    out_dir = os.path.join(HERE, "results", args.name)
    raw_dir = os.path.join(out_dir, "raw")
    if os.path.isdir(raw_dir) and os.listdir(raw_dir) and not args.resume:
        raise SystemExit(f"{raw_dir} has results; pass --resume or pick another --name")
    os.makedirs(raw_dir, exist_ok=True)

    global SPEND
    SPEND = None
    mem0_paid = args.backend == "mem0_oss" and args.mem0_llm_url == "openai"
    if not (is_ollama(args.answerer_url) and is_ollama(args.judge_url)) or mem0_paid:
        SPEND = Spend(os.path.join(out_dir, "spend.json"), args.max_spend_usd, args.untracked_spend_usd,
                      resumed=args.resume)
        print(f"spend guard on: cap ${args.max_spend_usd:.2f}; {SPEND.line()}", flush=True)
    answer_tokens = AnswerTokens(os.path.join(out_dir, "answer_tokens.json"))
    answerer = make_llm(args.answerer_model, args.answerer_url, args.thinking, record=answer_tokens,
                        role="answerer")
    timer = CallTimer(answerer)
    judge = make_llm(args.judge_model, args.judge_url, args.thinking, role="judge")
    kwargs = {}
    if args.backend == "mem0_oss":
        kwargs = {"llm_model": args.mem0_llm, "ollama_url": ollama_root(MEM0_LLM_URL)}
        if mem0_paid:
            if not os.environ.get("OPENAI_API_KEY"):
                raise SystemExit("OPENAI_API_KEY is not set (needed for --mem0-llm-url openai)")
            kwargs = {"llm_model": args.mem0_llm, "llm_provider": "openai",
                      "wrap_create": lambda create: guard_extraction(create, args.mem0_llm)}
    if args.backend == "upii":
        kwargs = {"min_similarity": args.upii_min_similarity}
    backend = make_backend(args.backend, **kwargs)
    token_counter()  # load the tokenizer before anything is timed

    started = datetime.now(timezone.utc)
    load_start = load_average()
    t0 = time.monotonic()
    run_id = uuid.uuid4().hex[:8]
    store_build: list = []
    async with backend:
        runner = run_locomo if args.benchmark == "locomo" else run_longmemeval
        results = await runner(args, backend, answerer, judge, raw_dir, run_id, timer,
                               answer_tokens, store_build)
    metrics = cell_metrics(args.benchmark, results, args.cells) if results else {}
    wall = time.monotonic() - t0
    secs = [r.get("elapsed_s") for r in results if r.get("elapsed_s") is not None]

    summary = {
        "name": args.name, "benchmark": args.benchmark, "backend": args.backend,
        "command": "python bench/memory/run.py " + " ".join(args.argv),
        "questions": len(results),
        "scope": (f"conversations {args.conversations}, max {args.max_questions} per conversation"
                  if args.benchmark == "locomo" else f"max {args.max_questions} questions"),
        "categories": args.categories if args.benchmark == "locomo" else None,
        "overall": overall_score(metrics), "metrics": metrics,
        "cell_stats": cell_summary(results, args.cells),
        "latency": latency_summary(results, store_build),
        "load_average": {"start": load_start, "end": load_average()},
        "mean_seconds_per_question": round(sum(secs) / len(secs), 1) if secs else None,
        "wall_seconds": round(wall),
        "answerer": model_info(args.answerer_url, args.answerer_model),
        "judge": model_info(args.judge_url, args.judge_model),
        "thinking": args.thinking, "top_k": args.top_k,
        "resumed": bool(args.resume),
        "spend": dict(SPEND.data, total_usd=round(SPEND.usd, 4)) if SPEND else None,
        "mem0_config": getattr(backend, "config_record", None),
        "answer_prompt_tokens": answer_tokens.stats(),
        "context_guard_chars_per_token": CHARS_PER_TOKEN,
        "harness_commit": lock["harness"]["commit"],
        "dataset_sha256": lock["datasets"][args.benchmark]["sha256"],
        "upii_commit": git_commit(REPO), "upii_dirty": git_dirty(REPO),
        "python": platform.python_version(), "platform": platform.platform(),
        "packages": package_versions(),
        "started": started.isoformat(timespec="seconds"),
        "finished": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        **run_settings(args),
    }
    print(f"report: {write_report(out_dir, summary)}")
    print("overall:", summary["overall"])
    return summary


def main(argv=None) -> int:
    """CLI entry point: parse args, run the slice or a single benchmark, return an exit code."""
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    args = parse_args(argv)
    try:
        asyncio.run(run_slice(args) if args.slice else amain(args))
    except BudgetExceeded as e:
        print(f"stopped: {e}. Saved questions are kept; spend is in spend.json.", file=sys.stderr)
        return 3
    except ModelUnreachable as e:
        print(f"error: {e}", file=sys.stderr)
        return 4
    except ModelCallFailed as e:
        print(f"stopped: {e}. Saved questions are kept; rerun the same command with --resume.",
              file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
