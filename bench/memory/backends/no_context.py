"""No-context baseline: stores nothing and returns no memories.

The answer prompt then shows the harness's "(No relevant memories found)" line and
nothing else, so this row shows what the answering model gets right from the
question alone (for example from having seen the dataset before).
"""

from __future__ import annotations

from typing import Any

from . import BaseBackend


class NoContextBackend(BaseBackend):
    """No-context baseline: stores nothing and always returns empty search results.

    This backend measures the answering model's zero-shot capability — what it can
    answer from its own training or prior exposure to the dataset, with no memory.
    """

    name = "no_context"

    def _search(self, query: str, user_id: str, top_k: int) -> list[dict[str, Any]]:
        """Always return an empty list — this backend has no memory to search."""
        return []
