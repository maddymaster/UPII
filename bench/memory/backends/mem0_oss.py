"""Mem0 open source, in process.

The harness's own Mem0 mode talks to a Mem0 server in Docker; this machine has no
Docker, so this backend runs the ``mem0ai`` library directly: fact extraction with
a local Ollama model (default) or OpenAI gpt-4o-mini (``llm_provider="openai"``, the
model the Mem0 paper used), all-MiniLM-L6-v2 embeddings (same as upii), and an
on-disk Qdrant store in a temporary folder. Embeddings and the store stay local
either way; with OpenAI extraction only the conversation text sent for extraction
leaves the machine.

OpenAI extraction calls go through mem0's own client, not the harness's, so the
caller must pass ``wrap_create``: it wraps that client's
``chat.completions.create`` so the run's spend guard counts every extraction call.
The backend refuses to make OpenAI calls without it.

This is Mem0 OSS with our model choices, not Mem0's hosted platform; METHOD.md
says so wherever its numbers appear.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
from typing import Any, Callable

from . import iso_at

# mem0 sends usage telemetry to PostHog unless this is off. It is read once, when
# mem0 is first imported, so it is set here, before any import of mem0.
os.environ["MEM0_TELEMETRY"] = "False"


OPENAI_URL = "https://api.openai.com/v1"
DEFAULT_LOCAL_LLM = "qwen3.8:27b"
DEFAULT_OPENAI_LLM = "gpt-4o-mini"  # the Mem0 paper's model (arXiv 2504.19413, section 2.1)

# Settings of OpenAI extraction and where each one comes from. The Mem0 paper names the
# model and says "Where applicable, unless otherwise specified, we set the temperature to
# 0" (section 3.3); it states no top_p or max_tokens, so those are mem0ai 2.2.1's
# documented defaults (mem0/configs/llms/base.py).
OPENAI_LLM_SETTINGS = {"temperature": 0, "top_p": 0.1, "max_tokens": 2000}
OPENAI_LLM_SOURCES = {
    "model": "Mem0 paper, section 2.1: all language model operations use GPT-4o-mini",
    "temperature": "Mem0 paper, section 3.3: temperature 0 where applicable",
    "top_p": "not in the paper: mem0ai 2.2.1 default",
    "max_tokens": "not in the paper: mem0ai 2.2.1 default",
    "openai_base_url": "set explicitly so OPENAI_BASE_URL cannot send calls elsewhere",
}
# Fixed inside mem0ai 2.2.1's add() (not configurable); the same values as the paper's
# m = 10 recent messages and s = 10 similar memories (section 2.1).
LIBRARY_FIXED = {"recent_messages_m": 10, "similar_memories_s": 10}


def mem0_config(path: str, llm_model: str, ollama_url: str | None = None, *,
                provider: str = "ollama") -> dict:
    """Build the configuration dictionary that ``mem0.Memory.from_config()`` expects.

    Parameters
    ----------
    path : str
        Directory to hold the Qdrant database and history SQLite file.
    llm_model : str
        LLM model name (e.g. ``"qwen3.8:27b"`` or ``"gpt-4o-mini"``).
    ollama_url : str, optional
        Base URL of the local Ollama instance. Used only when *provider* is ``"ollama"``.
    provider : str
        Either ``"ollama"`` or ``"openai"``.

    Returns
    -------
    dict
        Full mem0 configuration including LLM, embedder, vector store and history DB paths.
    """
    if provider == "ollama":
        llm = {"provider": "ollama",
               "config": {"model": llm_model, "ollama_base_url": ollama_url, "temperature": 0}}
    elif provider == "openai":
        # No api_key here: mem0 reads OPENAI_API_KEY itself, so no key is ever recorded.
        llm = {"provider": "openai",
               "config": {"model": llm_model, "openai_base_url": OPENAI_URL, **OPENAI_LLM_SETTINGS}}
    else:
        raise ValueError(f"unknown mem0 llm provider {provider!r}; use 'ollama' or 'openai'")
    return {
        "llm": llm,
        "embedder": {"provider": "huggingface",
                     "config": {"model": "sentence-transformers/all-MiniLM-L6-v2"}},
        "vector_store": {"provider": "qdrant",
                         "config": {"path": path, "collection_name": "bench",
                                    "embedding_model_dims": 384, "on_disk": True}},
        "history_db_path": f"{path}/history.db",
    }


def _mem0_version() -> str | None:
    from importlib import metadata
    try:
        return metadata.version("mem0ai")
    except metadata.PackageNotFoundError:
        return None


class Mem0OSSBackend:
    """Mem0 OSS backend that runs the mem0ai library in-process with a local Ollama model or OpenAI extraction.

    Uses sentence-transformers/all-MiniLM-L6-v2 embeddings, on-disk Qdrant storage,
    and optionally wraps OpenAI chat.completions.create calls for spend tracking.
    """

    name = "mem0_oss"

    def __init__(self, llm_model: str | None = None, ollama_url: str = "http://127.0.0.1:11434",
                 memory: Any = None, llm_provider: str = "ollama",
                 wrap_create: Callable[[Callable], Callable] | None = None, **_: Any) -> None:
        """Create a Mem0 OSS backend backed by the mem0ai library in-process.

        Parameters
        ----------
        llm_model : str, optional
            LLM model name; falls back to default based on provider.
        ollama_url : str
            Ollama base URL when *llm_provider* is ``"ollama"``.
        memory : Memory, optional
            Pre-constructed mem0.Memory instance for testing/diagnosis.
        llm_provider : str
            Either ``"ollama"`` (local) or ``"openai"`` (extraction via OpenAI).
        wrap_create : callable, optional
            Wrapper around the OpenAI client's ``chat.completions.create`` so the
            run's spend guard counts every extraction call. Required when provider is ``"openai"``.
        """
        if llm_model is None:
            llm_model = DEFAULT_OPENAI_LLM if llm_provider == "openai" else DEFAULT_LOCAL_LLM
        if llm_provider == "openai":
            if wrap_create is None:
                raise ValueError("OpenAI extraction needs wrap_create: refusing paid calls the "
                                 "spend guard cannot see")
            if os.environ.get("OPENROUTER_API_KEY"):
                # mem0's OpenAI client sends every call to OpenRouter when this is set.
                raise ValueError("OPENROUTER_API_KEY is set: mem0 would send extraction to "
                                 "OpenRouter instead of OpenAI; unset it")
        self.root = tempfile.mkdtemp(prefix="mem0-bench-")
        cfg = mem0_config(self.root, llm_model,
                          ollama_url if llm_provider == "ollama" else None, provider=llm_provider)
        if memory is None:
            try:  # use the cached MiniLM model without asking the HF Hub (as upii does)
                from upii.analysis.embeddings import prefer_offline_if_cached
                prefer_offline_if_cached("sentence-transformers/all-MiniLM-L6-v2")
            except ImportError:
                pass
            from mem0 import Memory
            memory = Memory.from_config(cfg)
        self.m = memory
        if wrap_create is not None:
            completions = self.m.llm.client.chat.completions
            completions.create = wrap_create(completions.create)
        self.config_record = {
            "llm_provider": llm_provider,
            "config": cfg,
            "sources": OPENAI_LLM_SOURCES if llm_provider == "openai" else None,
            "library_fixed": LIBRARY_FIXED,
            "mem0ai": _mem0_version(),
        }

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.close()

    async def close(self) -> None:
        """Clean up the temporary Qdrant directory created for this backend instance."""
        shutil.rmtree(self.root, ignore_errors=True)

    async def get_user_profile(self, user_id: str) -> None:
        """Return the stored profile for *user_id*, or None if no profile exists.

        Mem0 OSS does not expose a profile API; returns None as a placeholder.
        """

    async def add(self, messages: list[dict], user_id: str, timestamp=None, **_: Any) -> dict | None:
        """Add *messages* to the mem0 store for *user_id*, with session-date tagging.

        Parameters
        ----------
        messages : list of dict
            List of message dicts with ``"role"`` and ``"content"`` keys.
        user_id : str
            The user whose memory is being extended.
        timestamp : int, optional
            Epoch timestamp; used to tag messages with session date (YYYY-MM-DD).

        Returns
        -------
        dict or None
            Extracted memories, or None on error (including budget-exceeded stops).
        """

    async def search(self, query: str, user_id: str, top_k: int = 200, **_: Any) -> list[dict]:
        """Search mem0 memory store for *query* belonging to *user_id*.

        Parameters
        ----------
        query : str
            Text query to search against the stored memories.
        user_id : str
            Filter results to this user's memories only.
        top_k : int
            Maximum number of results to return.

        Returns
        -------
        list of dict
            Memory results with ``id``, ``memory``, ``score`` and ``created_at`` keys.
        """

    async def delete_user(self, user_id: str) -> bool:
        """Delete all stored memories for *user_id* from the Qdrant store and history DB.

        Returns True on success; raises on error.
        """
        # The OSS SDK rejects ``timestamp``; the session date goes into the text (so
        # extracted facts can carry it) and into metadata (so search can return it).
        created = iso_at(timestamp)
        if created:
            day = created[:10]
            messages = [{**m, "content": f"({day}) {m.get('content', '')}"} for m in messages]
        try:
            return await asyncio.to_thread(self.m.add, messages, user_id=user_id,
                                           metadata={"session_date": created})
        except Exception:  # the harness counts None as a failed chunk
            # (BudgetExceeded is a BaseException, so a spend stop is never swallowed here)
            return None

    async def search(self, query: str, user_id: str, top_k: int = 200, **_: Any) -> list[dict]:
        res = await asyncio.to_thread(self.m.search, query, top_k=top_k,
                                      filters={"user_id": user_id}, threshold=0.0)
        rows = res.get("results", res) if isinstance(res, dict) else res
        return [{"id": r.get("id", ""), "memory": r.get("memory", ""), "score": r.get("score", 0.0),
                 "created_at": (r.get("metadata") or {}).get("session_date") or r.get("created_at", "")}
                for r in rows]

    async def delete_user(self, user_id: str) -> bool:
        await asyncio.to_thread(self.m.delete_all, user_id=user_id)
        return True
