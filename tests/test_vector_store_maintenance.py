"""Tests for LanceDB vector-store maintenance (compaction + version cleanup).

Covers:
- Multiple appends create many versions; run_maintenance collapses them.
- Search and count are identical before and after maintenance (correctness).
- Maintenance on a fresh or empty table is safe (no-op).
- Default-grace maintenance does not break a reader holding an older version,
  nor concurrent searches and writes (what `upii serve` does).
- offline=True deletes versions a reader may still use, so it runs only when no
  other process has the store open: every process that opens the store holds a
  lock file in <store>/locks/, and maintenance refuses if any is held.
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



# -- store locks: offline maintenance vs other processes (T-087) --------------

_HELPER = r"""
import os, sys
mode, root, vec = sys.argv[1], sys.argv[2], sys.argv[3]
if mode == "server":
    from upii.api.server import use_data_dir, create_app
    use_data_dir(root)  # loads root/.upii_config.yaml, as `upii serve` does
    from fastapi.testclient import TestClient
    client = TestClient(create_app(), base_url="http://127.0.0.1")
    client.__enter__()  # runs the startup hook, which registers the server as a reader
else:
    os.chdir(root)
    from upii.core.config import config
    config.vector_store_path = vec
    if mode == "reader":
        from upii.storage.vector import LocalVectorStore
        LocalVectorStore()
    elif mode == "maintenance":  # holds maintenance.lock, as a running offline cleanup does
        from upii.storage.vector import _take_maintenance_lock
        assert _take_maintenance_lock(os.path.realpath(vec), 0) is not None
print("ready", flush=True)
sys.stdin.read()
"""


@pytest.fixture()
def procs():
    """Start helper processes (a server, a plain reader, or a maintenance-lock holder);
    any still running at the end are killed."""
    import subprocess
    import threading

    started = []

    def start(mode: str, root: str, vec: str = ""):
        env = dict(os.environ)
        env["PYTHONPATH"] = os.path.abspath(_REPO_SRC) + os.pathsep + env.get("PYTHONPATH", "")
        proc = subprocess.Popen(
            [sys.executable, "-c", _HELPER, mode, root, vec],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, env=env,
        )
        started.append(proc)
        line = []
        t = threading.Thread(target=lambda: line.append(proc.stdout.readline()))
        t.start()
        t.join(180)
        if not line or line[0].strip() != "ready":
            proc.kill()
            raise AssertionError(f"{mode} helper did not start: {proc.stderr.read()[-2000:]}")
        return proc

    yield start
    for proc in started:
        if proc.poll() is None:
            proc.kill()
        proc.wait(30)
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            stream.close()


def _stop(proc) -> None:
    """Clean exit: the helper's lock file is removed at exit."""
    proc.stdin.close()
    assert proc.wait(60) == 0


def _crash(proc) -> None:
    """SIGKILL (TerminateProcess on Windows): no exit handlers run, the lock file stays."""
    proc.kill()
    proc.wait(60)


@pytest.fixture()
def memory(tmp_path, monkeypatch):
    """A memory folder whose .upii_config.yaml puts the store in <root>/vectors; this
    process uses the same store and seeds it with several versions."""
    from upii.core.config import config

    root = tmp_path / "mem"
    root.mkdir()
    vec = str(root / "vectors")

    def setup(db_path=None):
        lines = ["vector_store_path: vectors"]
        if db_path is not None:
            lines.append(f"db_path: {db_path}")
        (root / ".upii_config.yaml").write_text("\n".join(lines) + "\n")
        monkeypatch.setattr(config, "vector_store_path", vec)
        from upii.storage.vector import LocalVectorStore

        store = LocalVectorStore()
        for k in range(5):
            store.add([_chunk(k * 10 + j, "seed") for j in range(3)])
        return store

    return str(root), vec, setup


def _versions(store) -> int:
    return len(store._get_table().list_versions())


def _lock_files(vec: str):
    return sorted(os.listdir(os.path.join(vec, "locks")))


@pytest.mark.parametrize("layout", ["default", "db_in_subfolder", "db_outside_memory_folder"])
def test_offline_refuses_while_server_runs_whatever_db_path(memory, procs, tmp_path, layout):
    """QA case 1: the server's lock is on the vector store itself, so where db_path
    points does not matter."""
    root, vec, setup = memory
    db_path = {
        "default": None,
        "db_in_subfolder": "db/upii.db",
        "db_outside_memory_folder": str(tmp_path / "elsewhere" / "upii.db"),
    }[layout]
    if db_path is not None:
        os.makedirs(os.path.dirname(os.path.join(root, db_path)), exist_ok=True)
    store = setup(db_path)
    before = _versions(store)

    server = procs("server", root)
    result = store.run_maintenance(offline=True)
    assert result["error"] == "store_in_use"
    assert _versions(store) == before

    _stop(server)
    result = store.run_maintenance(offline=True)
    assert result["error"] is None
    assert result["versions_after"] == 1


@pytest.mark.parametrize("discovery", ["absent", "corrupt", "unreadable"])
def test_discovery_file_plays_no_part(memory, procs, discovery):
    """QA case 2: no discovery file (the server could not write it, or it was
    deleted) still refuses; a corrupt or unreadable one neither blocks nor allows."""
    if discovery == "unreadable" and (os.name == "nt" or os.geteuid() == 0):
        pytest.skip("needs POSIX permissions and a non-root user")
    root, vec, setup = memory
    store = setup()
    serve_file = os.path.join(root, ".upii_serve.json")
    if discovery != "absent":
        with open(serve_file, "w") as fh:
            fh.write("{not json")
        if discovery == "unreadable":
            os.chmod(serve_file, 0)
    before = _versions(store)
    try:
        server = procs("server", root)
        if discovery == "absent":
            assert not os.path.exists(serve_file)
        assert store.run_maintenance(offline=True)["error"] == "store_in_use"
        assert _versions(store) == before

        _stop(server)
        assert store.run_maintenance(offline=True)["error"] is None
    finally:
        if os.path.exists(serve_file):
            os.chmod(serve_file, 0o600)


def test_two_servers_on_one_store(memory, procs):
    """Every server holds its own lock: maintenance refuses until both are gone."""
    root, vec, setup = memory
    store = setup()
    before = _versions(store)
    first, second = procs("server", root), procs("server", root)
    assert len(_lock_files(vec)) == 3  # this process + two servers

    assert store.run_maintenance(offline=True)["error"] == "store_in_use"
    _crash(first)
    assert store.run_maintenance(offline=True)["error"] == "store_in_use"
    assert _versions(store) == before

    _crash(second)
    result = store.run_maintenance(offline=True)
    assert result["error"] is None
    assert result["versions_after"] == 1
    assert len(_lock_files(vec)) == 1  # both stale files removed; this process's stays


def test_crashed_server_leaves_a_stale_lock_file(memory, procs):
    """A killed process leaves its lock file, but the OS has released the lock: the
    file is stale, maintenance removes it and runs."""
    root, vec, setup = memory
    store = setup()
    server = procs("server", root)
    files = _lock_files(vec)
    assert len(files) == 2

    _crash(server)
    assert _lock_files(vec) == files  # the file is still there
    result = store.run_maintenance(offline=True)
    assert result["error"] is None
    assert len(_lock_files(vec)) == 1


def test_a_plain_reader_blocks_offline_maintenance(memory, procs):
    """Not only the server: any process that opened the store (MCP server, overlay,
    watcher, CLI) holds a lock."""
    root, vec, setup = memory
    store = setup()
    reader = procs("reader", root, vec)
    assert store.run_maintenance(offline=True)["error"] == "store_in_use"
    _stop(reader)
    assert store.run_maintenance(offline=True)["error"] is None


def test_default_mode_runs_while_a_server_runs(memory, procs):
    """The default (grace period) mode is the one allowed with a server up."""
    root, vec, setup = memory
    store = setup()
    procs("server", root)
    assert store.run_maintenance()["error"] is None


def test_running_maintenance_blocks_new_readers_and_servers(tmp_path, procs, monkeypatch):
    """While offline maintenance holds maintenance.lock, a process opening the store
    waits, then refuses; a server refuses to start. Afterwards both work."""
    from fastapi.testclient import TestClient

    from upii.api.server import create_app
    from upii.core.config import config
    from upii.core.errors import StorageError
    from upii.storage import vector
    from upii.storage.vector import LocalVectorStore

    vec = str(tmp_path / "vectors")
    os.makedirs(vec)
    monkeypatch.setattr(config, "vector_store_path", vec)
    monkeypatch.setattr(vector, "REGISTER_TIMEOUT_S", 0.5)
    holder = procs("maintenance", str(tmp_path), vec)

    with pytest.raises(StorageError, match="Offline maintenance is running"):
        LocalVectorStore()
    with pytest.raises(StorageError, match="Offline maintenance is running"):
        with TestClient(create_app(), base_url="http://127.0.0.1"):
            pass
    assert not os.path.exists(os.path.join(vec, "locks")) or _lock_files(vec) == []

    _stop(holder)
    LocalVectorStore()
    assert len(_lock_files(vec)) == 1


def test_lock_failure_fails_closed(tmp_path, monkeypatch):
    """If the lock cannot be taken, the store does not open and the server does not
    start (no silent serving without protection)."""
    from fastapi.testclient import TestClient

    from upii.api.server import create_app
    from upii.core.config import config
    from upii.core.errors import StorageError
    from upii.storage import vector
    from upii.storage.vector import LocalVectorStore

    # locks/ cannot be created: a file is in the way, the store folder is writable.
    vec = str(tmp_path / "vectors")
    os.makedirs(vec)
    open(os.path.join(vec, "locks"), "w").close()
    monkeypatch.setattr(config, "vector_store_path", vec)
    with pytest.raises(StorageError, match="Cannot take the store lock"):
        LocalVectorStore()
    with pytest.raises(StorageError, match="Cannot take the store lock"):
        with TestClient(create_app(), base_url="http://127.0.0.1"):
            pass

    # the lock call itself fails (maintenance.lock is taken, the reader's file is not)
    vec2 = str(tmp_path / "vectors2")
    monkeypatch.setattr(config, "vector_store_path", vec2)
    calls = []
    real = vector._try_lock

    def failing(fd):
        calls.append(fd)
        return real(fd) if len(calls) == 1 else False

    monkeypatch.setattr(vector, "_try_lock", failing)
    with pytest.raises(StorageError, match="Cannot take the store lock"):
        LocalVectorStore()


@pytest.mark.skipif(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                    reason="needs POSIX permissions and a non-root user")
def test_read_only_store_opens_without_lock_and_cannot_be_cleaned(memory, caplog):
    """The one exception: a store folder this account cannot write is opened without
    a lock (a warning says so); offline maintenance cannot run on it either."""
    from upii.storage import vector
    from upii.storage.vector import LocalVectorStore

    root, vec, setup = memory
    setup()
    vector._release_all_store_locks()
    os.chmod(vec, 0o555)
    try:
        with caplog.at_level("WARNING", logger="upii.vector"):
            store = LocalVectorStore()
        assert "Read-only vector store" in caplog.text
        assert len(store.search([1.0] * 8, limit=5)) == 5
        before = _versions(store)
        # the table's own folder is still writable: the refusal must not rely on that
        assert store.run_maintenance(offline=True)["error"] == "store_read_only"
        assert _versions(store) == before
    finally:
        os.chmod(vec, 0o755)


# -- automatic maintenance after writes (T-085) --------------------------------
#
# Every add / delete / delete_chunks checks the table's version number before and
# after the write; crossing a multiple of AUTO_MAINTENANCE_EVERY runs grace-mode
# maintenance once. Most tests use a small threshold and no grace, for speed, and
# unique content per edit, so the bounds are about versions, not repeated rows.

def _auto(monkeypatch, every=10, grace=timedelta(0)):
    from upii.storage import vector

    monkeypatch.setattr(vector, "AUTO_MAINTENANCE_EVERY", every, raising=False)
    monkeypatch.setattr(vector, "MAINTENANCE_GRACE", grace, raising=False)
    monkeypatch.setattr(vector, "_auto_state", {}, raising=False)  # a fresh process
    return vector


def _spy_optimize(monkeypatch, store, fail=None):
    """Record every table.optimize call (its keyword arguments); optionally raise."""
    calls = []
    table_cls = type(store._get_table())
    real = table_cls.optimize

    def spy(self, *args, **kwargs):
        calls.append(kwargs)
        if fail is not None:
            raise fail
        return real(self, *args, **kwargs)

    monkeypatch.setattr(table_cls, "optimize", spy)
    return calls


def _seeded(n=1):
    """A store whose table exists, after n single-row appends (versions 1..n)."""
    from upii.storage.vector import LocalVectorStore

    store = LocalVectorStore()
    for i in range(n):
        store.add([_chunk(i, "seed")])
    return store


def _versions(store) -> int:
    return len(store._get_table().list_versions())


def _dir_bytes(path) -> int:
    return sum(os.path.getsize(os.path.join(d, f)) for d, _, fs in os.walk(path) for f in fs)


def test_auto_maintenance_is_not_run_on_every_write(workdir, monkeypatch):
    """Threshold 10: one write runs nothing; 25 writes in all run it exactly twice
    (versions 10 and 20 crossed)."""
    _auto(monkeypatch, every=10)
    store = _seeded(1)
    calls = _spy_optimize(monkeypatch, store)
    store.add([_chunk(1, "w")])
    assert calls == []
    for i in range(2, 25):
        store.add([_chunk(i, "w")])
    assert len(calls) == 2


def test_auto_maintenance_counts_across_short_lived_store_objects(workdir, monkeypatch):
    """Callers make a new LocalVectorStore per request or command; the table version is
    the counter, so a new object per write still triggers."""
    from upii.storage.vector import LocalVectorStore

    _auto(monkeypatch, every=10)
    calls = _spy_optimize(monkeypatch, _seeded(1))
    for i in range(1, 25):
        LocalVectorStore().add([_chunk(i, "w")])
    assert len(calls) == 2


def test_auto_maintenance_uses_the_grace_period_never_offline(workdir, monkeypatch):
    """With the default grace, the automatic run passes the 5-minute grace to optimize,
    and never takes the offline path (no maintenance.lock, no zero grace)."""
    from upii.storage import vector

    _auto(monkeypatch, every=10, grace=timedelta(minutes=5))
    store = _seeded(1)
    calls = _spy_optimize(monkeypatch, store)
    offline = []
    real_take = vector._take_maintenance_lock
    monkeypatch.setattr(vector, "_take_maintenance_lock",
                        lambda *a, **k: offline.append(a) or real_take(*a, **k))
    scans = []  # the reader scan only offline maintenance does
    real_scan = vector._other_readers
    monkeypatch.setattr(vector, "_other_readers", lambda *a: scans.append(a) or real_scan(*a))
    for i in range(1, 12):
        store.add([_chunk(i, "w")])
    assert calls == [{"cleanup_older_than": timedelta(minutes=5)}]
    assert offline == [] and scans == []
    assert vector.MAINTENANCE_GRACE == timedelta(minutes=5)


def test_auto_maintenance_default_threshold_and_grace():
    """The documented defaults: every 100 table versions, 5-minute grace."""
    from upii.storage import vector

    assert vector.AUTO_MAINTENANCE_EVERY == 100
    assert vector.MAINTENANCE_GRACE == timedelta(minutes=5)


def test_auto_maintenance_real_grace_and_catch_up(workdir, monkeypatch):
    """A run keeps versions younger than the grace; the first write after the grace
    has passed runs maintenance again (catch-up) and removes them."""
    import time

    _auto(monkeypatch, every=10, grace=timedelta(seconds=1.5))
    store = _seeded(1)
    calls = _spy_optimize(monkeypatch, store)
    for i in range(1, 10):  # version 10: first run, every version is still young
        store.add([_chunk(i, "w")])
    assert len(calls) == 1
    assert _versions(store) > 5
    store.add([_chunk(10, "w")])  # within the grace: no catch-up yet
    assert len(calls) == 1
    time.sleep(1.8)
    store.add([_chunk(11, "w")])  # after the grace: catch-up, without a new crossing
    assert len(calls) == 2
    assert _versions(store) <= 3
    assert store.count() == 12


def test_auto_maintenance_first_write_in_a_new_process(workdir, monkeypatch):
    """A store that already holds more versions than the threshold (from before T-085,
    or a burst in an earlier process) is maintained on this process's first write,
    once."""
    from upii.storage.vector import LocalVectorStore

    _auto(monkeypatch, every=10**9)  # build up versions with no automatic run
    store = _seeded(25)
    assert _versions(store) == 25
    _auto(monkeypatch, every=10)  # a new process
    store = LocalVectorStore()
    calls = _spy_optimize(monkeypatch, store)
    store.add([_chunk(100, "w")])  # version 26: no multiple of 10 crossed
    assert len(calls) == 1
    assert _versions(store) <= 2
    store.add([_chunk(101, "w")])
    assert len(calls) == 1


@pytest.mark.parametrize("method", ["add", "delete", "delete_chunks"])
def test_auto_maintenance_failure_never_fails_the_write(workdir, monkeypatch, caplog, method):
    """If maintenance raises, the write that triggered it still succeeds and one
    warning is logged, without the error text (it can name rows)."""
    import logging

    _auto(monkeypatch, every=10, grace=timedelta(hours=1))
    store = _seeded(9)  # the next write makes version 10
    _spy_optimize(monkeypatch, store, fail=RuntimeError("SECRET-ROW doc_seed_3 boom"))
    caplog.set_level(logging.DEBUG, logger="upii.vector")
    if method == "add":
        store.add([_chunk(50, "w")])
        assert store.count() == 10
    elif method == "delete":
        store.delete("doc_seed_3")
        assert store.count() == 8
    else:
        store.delete_chunks(["seed_4"])
        assert store.count() == 8
    store.add([_chunk(51, "w")])  # no second warning: the retry waits for the grace
    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warnings) == 1, [r.getMessage() for r in warnings]
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "SECRET-ROW" not in text and "doc_seed_3" not in text
    assert not any(r.exc_info for r in caplog.records)


def test_auto_maintenance_keeps_old_reader_and_other_process_writer_working(workdir, monkeypatch):
    """With the real 5-minute grace: a reader holding an older version keeps reading,
    and a writer in another process appending at the same time loses nothing, while
    this process's writes trigger automatic maintenance."""
    import subprocess

    _auto(monkeypatch, every=5, grace=timedelta(minutes=5))
    store = _seeded(3)
    calls = _spy_optimize(monkeypatch, store)
    reader = store._get_table()
    rows_before = len(_read_all(reader))

    writer = (
        "import sys\n"
        "from upii.core.config import config\n"
        "config.vector_store_path = sys.argv[1]\n"
        "from upii.core.types import Chunk\n"
        "from upii.storage.vector import LocalVectorStore\n"
        "for i in range(40):\n"
        "    LocalVectorStore().add([Chunk(doc_hash=f'doc_p_{i}', chunk_hash=f'p_{i}',\n"
        "        text=f'text p {i}', start_char=0, end_char=0, embedding=[0.5] * 8)])\n"
        "print('done', flush=True)\n"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = os.path.abspath(_REPO_SRC) + os.pathsep + env.get("PYTHONPATH", "")
    from upii.core.config import config
    proc = subprocess.Popen([sys.executable, "-c", writer, config.vector_store_path],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
    for i in range(30):
        store.add([_chunk(i, "w")])
    out, err = proc.communicate(timeout=300)
    assert proc.returncode == 0 and "done" in out, err[-2000:]
    assert calls, "automatic maintenance did not run"
    assert len(_read_all(reader)) == rows_before
    from upii.storage.vector import LocalVectorStore
    assert LocalVectorStore().count() == 3 + 30 + 40


def _pipeline_env(tmp_path):
    from upii.storage.db import DB

    db = DB()
    db.init_db()
    notes = tmp_path / "notes"
    notes.mkdir()
    return db, notes


def _ingest_dir(notes, db, store):
    from test_incremental import FakeEmbedder
    from upii.ingestion.chunker import RecursiveChunker
    from upii.ingestion.loader import LocalLoader
    from upii.ingestion.pipeline import ingest_documents

    return ingest_documents(LocalLoader().load(str(notes)), db, store, FakeEmbedder(),
                            RecursiveChunker())


def _edit_all(notes, round_):
    for f in sorted(notes.iterdir()):
        f.write_text(f"{f.stem} edit {round_}: " + " ".join(
            f"word{round_}x{i}" for i in range(40)), encoding="utf-8")


def _edits_and_deletes(tmp_path, store, rounds=8):
    """Ingest 6 files, edit every file in each round, deleting one file per round
    after round 3; returns the version count after each round."""
    from upii.ingestion.pipeline import remove_document

    db, notes = _pipeline_env(tmp_path)
    for k in range(6):
        (notes / f"note{k}.md").write_text(f"note {k} first", encoding="utf-8")
    _ingest_dir(notes, db, store)
    seen = []
    for r in range(rounds):
        _edit_all(notes, r)
        _ingest_dir(notes, db, store)
        if r >= 3:
            victim = sorted(notes.iterdir())[0]
            remove_document(db, store, path=str(victim))
            victim.unlink()
        seen.append(_versions(store))
    return db, notes, seen


def test_edits_and_deletes_keep_versions_and_size_bounded(tmp_path, monkeypatch):
    """Acceptance: editing and deleting documents through the ingest pipeline keeps the
    number of table versions bounded and the store size near a fresh copy of the live
    rows. The control (trigger off) shows the versions grow with every write."""
    import lancedb

    from upii.core.config import config
    from upii.storage.vector import LocalVectorStore

    monkeypatch.setattr(config, "db_path", str(tmp_path / "ctl" / "upii.db"))
    monkeypatch.setattr(config, "vector_store_path", str(tmp_path / "ctl" / "vectors"))
    (tmp_path / "ctl").mkdir()
    _auto(monkeypatch, every=10**9)
    _, _, control = _edits_and_deletes(tmp_path / "ctl", LocalVectorStore())
    assert control[-1] > 40 and control == sorted(control)

    (tmp_path / "auto").mkdir()
    monkeypatch.setattr(config, "db_path", str(tmp_path / "auto" / "upii.db"))
    monkeypatch.setattr(config, "vector_store_path", str(tmp_path / "auto" / "vectors"))
    _auto(monkeypatch, every=10)
    store = LocalVectorStore()
    db, notes, seen = _edits_and_deletes(tmp_path / "auto", store)
    assert max(seen) <= 10 + 8, seen  # threshold plus one round's writes at most

    live = store._get_table().to_arrow()
    assert live.num_rows == store.count() > 0
    fresh = tmp_path / "fresh"
    lancedb.connect(str(fresh)).create_table("vectors", data=live)
    assert _dir_bytes(config.vector_store_path) <= 3 * _dir_bytes(fresh)
    assert _dir_bytes(config.vector_store_path) < _dir_bytes(tmp_path / "ctl" / "vectors")


def test_batch_ingest_of_many_edits_stays_bounded(tmp_path, monkeypatch):
    """One ingest_documents run that edits many files (a delete per edited file plus
    buffered adds) triggers on its own, ends bounded, and every live row is there."""
    from upii.core.config import config
    from upii.storage.vector import LocalVectorStore

    monkeypatch.setattr(config, "db_path", str(tmp_path / "upii.db"))
    monkeypatch.setattr(config, "vector_store_path", str(tmp_path / "vectors"))
    _auto(monkeypatch, every=10)
    store = LocalVectorStore()
    db, notes = _pipeline_env(tmp_path)
    for k in range(30):
        (notes / f"n{k:02d}.md").write_text(f"note {k} first", encoding="utf-8")
    _ingest_dir(notes, db, store)
    calls = _spy_optimize(monkeypatch, store)
    _edit_all(notes, 1)
    results = _ingest_dir(notes, db, store)
    assert [r.status for r in results] == ["updated"] * 30
    assert len(calls) >= 2
    assert _versions(store) <= 10 + 2
    conn = db.get_connection()
    n_chunks = conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
    conn.close()
    assert store.count() == n_chunks
    texts = {r["text"] for r in store._get_table().to_arrow().to_pylist()}
    assert all(any(f"n{k:02d} edit 1" in t for t in texts) for k in range(30))
