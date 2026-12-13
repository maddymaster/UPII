"""Tests for LanceDB vector-store maintenance (compaction + version cleanup).

Covers:
- Multiple appends create many versions; run_maintenance collapses them.
- Search and count are identical before and after maintenance (correctness).
- Maintenance on a fresh or empty table is safe (no-op).
"""

import os
import sys
from datetime import timedelta

import pytest

# Ensure the repo src directory is on the path so we can import upii.
_REPO_SRC = os.path.join(os.path.dirname(__file__), "..", "src")
sys.path.insert(0, os.path.abspath(_REPO_SRC))


@pytest.fixture()
def workdir(tmp_path):
    """A temporary LanceDB + SQLite workspace; cleaned up after the test."""
    d = str(tmp_path)
    from upii.core import config as cfg
    cfg.config.db_path = os.path.join(d, "upii.db")
    cfg.config.vector_store_path = os.path.join(d, "vectors")
    yield d


def _make_chunks(vec_store, n: int):
    """Add *n* chunks via the vector store's add() method."""
    from upii.core.types import Chunk
    import time

    ts_base = time.monotonic_ns()  # avoid same-second collisions
    for i in range(n):
        chunk = Chunk(
            doc_hash=f"doc_maint_{i}",
            chunk_hash=f"chunk_maint_{ts_base + i}_{i}",
            text=f"text payload number {i:06d}" * 10,
            start_char=0,
            end_char=0,
            embedding=[float(i)] * 8,
        )
        vec_store.add([chunk])


def test_many_appends_then_maintenance_reduces_versions(workdir):
    """After many appends, run_maintenance collapses versions to 1."""
    from upii.storage.vector import LocalVectorStore

    vec = LocalVectorStore()
    # Each append creates a dataset version.
    for _ in range(20):
        _make_chunks(vec, 10)

    versions_before = vec._get_table().list_versions().__len__()
    assert versions_before > 1, f"Expected many versions, got {versions_before}"

    result = vec.run_maintenance(offline=True)
    assert result["error"] is None
    assert result["versions_after"] == 1


def test_search_count_unchanged_by_maintenance(workdir):
    """Search and count give the same results before and after maintenance."""
    from upii.storage.vector import LocalVectorStore

    vec = LocalVectorStore()
    _make_chunks(vec, 50)

    # Capture baseline.
    count_before = vec.count()
    query_vec = [1.0] * 8
    results_before = sorted(r.chunk_hash for r in vec.search(query_vec, limit=60))

    result = vec.run_maintenance(offline=True)
    assert result["error"] is None

    count_after = vec.count()
    results_after = sorted(r.chunk_hash for r in vec.search(query_vec, limit=60))

    assert count_before == count_after
    assert results_before == results_after


def test_maintenance_on_fresh_store_is_safe(workdir):
    """Running maintenance before any writes is a no-op that does not crash."""
    from upii.storage.vector import LocalVectorStore

    vec = LocalVectorStore()
    result = vec.run_maintenance()
    assert result["error"] is None
    assert result["versions_before"] == 0


def test_maintenance_on_empty_table_is_safe(workdir):
    """Maintenance on a table with all rows deleted is safe."""
    from upii.storage.vector import LocalVectorStore

    vec = LocalVectorStore()
    # Create via LanceDB raw (dict data that matches the table schema).
    vec.db.create_table(vec.table_name, data=[{
        "id": "keep", "vector": [0.0] * 8, "text": "",
        "doc_id": "keep", "timestamp": "2000-01-01T00:00:00",
    }])
    vec.delete_chunks(["keep"])  # delete the only row to leave a real empty table
    result = vec.run_maintenance(offline=True)
    assert result["error"] is None
