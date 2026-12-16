"""Tests for LanceDB vector-store maintenance (compaction + version cleanup).

Covers:
- Multiple appends create many versions; run_maintenance collapses them.
- Search and count are identical before and after maintenance (correctness).
- Maintenance on a fresh or empty table is safe (no-op).
- Default-grace maintenance does not break a reader holding an older version,
  nor concurrent searches and writes (what `upii serve` does).
- offline=True deletes versions a reader may still use, so it refuses to run
  while a `upii serve` is running for the same memory folder.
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


# -- safety while a server is running (T-087) ---------------------------------

def _chunk(i: int, tag: str = "c"):
    from upii.core.types import Chunk

    return Chunk(
        doc_hash=f"doc_{tag}_{i}",
        chunk_hash=f"{tag}_{i}",
        text=f"text {tag} {i}",
        start_char=0,
        end_char=0,
        embedding=[float(i % 7) + 0.5] * 8,
    )


def _table_with_old_reader(n_appends: int = 5):
    """Build a table in several appends, open a reader on the latest version, then
    move the table on with another append and a delete (as an ingest edit does).
    Returns (writer store, reader's table handle pinned at the older version)."""
    from upii.storage.vector import LocalVectorStore

    writer = LocalVectorStore()
    for k in range(n_appends):
        writer.add([_chunk(k * 10 + j, "old") for j in range(5)])
    reader_table = LocalVectorStore()._get_table()  # a request that opened the table
    old_version = reader_table.version
    writer.add([_chunk(j, "new") for j in range(5)])
    writer.delete_chunks(["old_0"])
    assert writer._get_table().version > old_version
    return writer, reader_table


def _read_all(table):
    return table.search([1.0] * 8).limit(100).to_list()


def test_default_grace_keeps_reader_on_old_version_working(workdir):
    """A search that opened the table before a write keeps working after
    default (5-minute grace) maintenance compacts and cleans up."""
    writer, reader_table = _table_with_old_reader()
    rows_before = len(_read_all(reader_table))

    result = writer.run_maintenance()
    assert result["error"] is None

    assert len(_read_all(reader_table)) == rows_before


def test_offline_maintenance_breaks_reader_on_old_version(workdir):
    """Records the hazard: offline=True (no grace) deletes the files an older
    version uses, so a reader still on that version fails. This is why
    offline=True is for batch runs with no server only."""
    writer, reader_table = _table_with_old_reader()
    _read_all(reader_table)

    result = writer.run_maintenance(offline=True)
    assert result["error"] is None
    assert result["versions_after"] == 1

    with pytest.raises(Exception):
        _read_all(reader_table)


def test_default_grace_maintenance_during_concurrent_search_and_write(workdir):
    """Searches (a new store per request, like `upii serve`) and a writer run
    while default maintenance runs repeatedly: nothing fails, no row is lost."""
    import threading

    from upii.storage.vector import LocalVectorStore

    seed = LocalVectorStore()
    for k in range(5):
        seed.add([_chunk(k * 10 + j, "seed") for j in range(5)])

    errors = []
    stop = threading.Event()
    n_writes = 30

    def searcher():
        while not stop.is_set():
            try:
                LocalVectorStore().search([1.0] * 8, limit=20)
            except Exception as e:  # pragma: no cover - reported below
                errors.append(f"search: {type(e).__name__}: {e}")

    def write_loop():
        store = LocalVectorStore()
        for i in range(n_writes):
            try:
                store.add([_chunk(i, "w")])
            except Exception as e:  # pragma: no cover - reported below
                errors.append(f"write: {type(e).__name__}: {e}")

    searchers = [threading.Thread(target=searcher) for _ in range(3)]
    writer = threading.Thread(target=write_loop)
    for t in searchers:
        t.start()
    writer.start()
    maint = LocalVectorStore()
    results = []
    while writer.is_alive():
        results.append(maint.run_maintenance())
    writer.join()
    results.append(maint.run_maintenance())
    stop.set()
    for t in searchers:
        t.join()

    assert errors == []
    assert [r["error"] for r in results if r["error"]] == []
    assert LocalVectorStore().count() == 25 + n_writes


def _write_serve_file(folder: str, pid: int) -> None:
    import json

    from upii.cli import SERVE_FILE

    with open(os.path.join(folder, SERVE_FILE), "w") as fh:
        json.dump({"pid": pid, "port": 8765, "instance": "test"}, fh)


def _dead_pid() -> int:
    import subprocess

    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


def test_offline_refuses_while_server_running(workdir, caplog):
    """offline=True does nothing while a live `upii serve` owns the memory folder."""
    from upii.storage.vector import LocalVectorStore

    vec = LocalVectorStore()
    for _ in range(5):
        _make_chunks(vec, 3)
    versions = len(vec._get_table().list_versions())
    _write_serve_file(workdir, os.getpid())  # this process is alive

    with caplog.at_level("WARNING", logger="upii.vector"):
        result = vec.run_maintenance(offline=True)

    assert result["error"] == "server_running"
    assert len(vec._get_table().list_versions()) == versions
    assert "upii serve" in caplog.text


@pytest.mark.skipif(os.name == "nt", reason="no pid liveness check on Windows")
def test_offline_runs_when_serve_file_is_stale(workdir):
    """A discovery file left by a server that has exited does not block offline mode."""
    from upii.storage.vector import LocalVectorStore

    vec = LocalVectorStore()
    for _ in range(5):
        _make_chunks(vec, 3)
    _write_serve_file(workdir, _dead_pid())

    result = vec.run_maintenance(offline=True)
    assert result["error"] is None
    assert result["versions_after"] == 1


def test_default_mode_runs_while_server_running(workdir):
    """The default (grace period) mode is the one allowed with a server up."""
    from upii.storage.vector import LocalVectorStore

    vec = LocalVectorStore()
    for _ in range(5):
        _make_chunks(vec, 3)
    _write_serve_file(workdir, os.getpid())

    result = vec.run_maintenance()
    assert result["error"] is None
