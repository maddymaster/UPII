"""Editing, copying and interrupted ingests never leave stale, lost or unsearchable memory.

Real SQLite and LanceDB in tmp_path, a deterministic hash embedder, no model.
"""
import hashlib
import os
from unittest.mock import patch

import numpy as np
import pytest

from upii.core.errors import StorageError
from upii.core.types import Task
from upii.ingestion.chunker import RecursiveChunker
from upii.ingestion.loader import LocalLoader
from upii.ingestion.pipeline import ingest_document, ingest_documents, remove_document
from upii.storage.db import DB
from upii.storage.vector import LocalVectorStore


class HashEmbedder:
    def __init__(self):
        self.calls = 0

    def embed(self, texts):
        self.calls += 1
        return [np.frombuffer(hashlib.sha256(t.encode()).digest()[:8], dtype=np.uint8)
                .astype("float32") / 255.0 for t in texts]


@pytest.fixture
def env(tmp_path):
    with patch("upii.core.config.config.db_path", str(tmp_path / "upii.db")), \
         patch("upii.core.config.config.vector_store_path", str(tmp_path / "vectors")):
        db = DB()
        db.init_db()
        yield db, LocalVectorStore(), tmp_path


def _write(path, text):
    path.write_text(text, encoding="utf-8")
    return path


def _docs(*paths):
    return [next(iter(LocalLoader().load(str(p)))) for p in paths]


def _single(db, vec, path, **kw):
    return ingest_document(_docs(path)[0], db, vec, HashEmbedder(), RecursiveChunker(), **kw)


def _batch(db, vec, *paths, embedder=None, **kw):
    return ingest_documents(_docs(*paths), db, vec, embedder or HashEmbedder(),
                            RecursiveChunker(), **kw)


def _batch_one(db, vec, path):
    return _batch(db, vec, path)[0]


def _stored(db, vec):
    """Text in each store; both must always agree."""
    conn = db.get_connection()
    try:
        sql = sorted(r[0] for r in conn.execute("SELECT text FROM chunks"))
    finally:
        conn.close()
    assert sorted(r["text"] for r in vec.chunk_rows()) == sql
    return sql


def _unindexed(db):
    conn = db.get_connection()
    try:
        return conn.execute("SELECT COUNT(*) FROM unindexed_documents").fetchone()[0]
    finally:
        conn.close()


class BrokenOnce:
    """A vector store whose writes fail until ``fixed`` is set."""

    def __init__(self, inner):
        self.inner, self.fixed = inner, False

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def add(self, chunks):
        if not self.fixed:
            raise StorageError("disk full")
        self.inner.add(chunks)


# -- editing a file into a copy of another ---------------------------------------
@pytest.mark.parametrize("ingest", [_single, _batch_one])
def test_edit_that_matches_another_file_drops_the_old_text(env, ingest):
    db, vec, tmp = env
    a, b = _write(tmp / "a.md", "old text"), _write(tmp / "b.md", "shared text")
    ingest(db, vec, a)
    ingest(db, vec, b)

    _write(a, "shared text")
    res = ingest(db, vec, a)

    assert (res.status, res.n_chunks, res.removed_chunks) == ("updated", 0, 1)
    assert _stored(db, vec) == ["shared text"]
    assert ingest(db, vec, a).status == "skipped"


def test_stale_text_left_by_an_earlier_version_is_cleared(env):
    db, vec, tmp = env
    a, b = _write(tmp / "a.md", "old text"), _write(tmp / "b.md", "shared text")
    _batch(db, vec, a, b)
    _write(a, "shared text")  # an earlier version skipped this edit and kept "old text"
    _single(db, vec, a)
    assert _stored(db, vec) == ["shared text"]


def test_edit_in_the_same_batch_as_its_copy(env):
    db, vec, tmp = env
    a, b = _write(tmp / "a.md", "old text"), _write(tmp / "b.md", "shared text")
    _single(db, vec, a)
    _write(a, "shared text")
    # b is still buffered when a's old version is deleted.
    assert [r.status for r in _batch(db, vec, b, a)] == ["ingested", "updated"]
    assert _stored(db, vec) == ["shared text"]


# -- copies ----------------------------------------------------------------------
@pytest.mark.parametrize("first,second", [("a.md", "b.md"), ("b.md", "a.md")])
def test_removing_one_copy_keeps_the_other(env, first, second):
    db, vec, tmp = env
    for name in ("a.md", "b.md"):
        _single(db, vec, _write(tmp / name, "same text"))

    assert remove_document(db, vec, path=str(tmp / first)) == 0
    assert _stored(db, vec) == ["same text"]
    assert [d["path"] for d in db.list_documents()] == [str(tmp / second)]

    assert remove_document(db, vec, path=str(tmp / second)) == 1
    assert _stored(db, vec) == []


def test_editing_one_copy_keeps_the_other(env):
    db, vec, tmp = env
    a, b = _write(tmp / "a.md", "same text"), _write(tmp / "b.md", "same text")
    _batch(db, vec, a, b)
    _write(a, "new text")
    res = _single(db, vec, a)
    assert (res.status, res.removed_chunks) == ("updated", 0)
    assert _stored(db, vec) == ["new text", "same text"]


def test_forced_ingest_of_a_copy_keeps_both_paths(env):
    db, vec, tmp = env
    a, b = _write(tmp / "a.md", "same text"), _write(tmp / "b.md", "same text")
    _single(db, vec, a)
    _single(db, vec, b, force=True)
    remove_document(db, vec, path=str(b))
    assert _stored(db, vec) == ["same text"]
    assert [d["path"] for d in db.list_documents()] == [str(a)]


def test_remove_by_hash_removes_every_copy(env):
    db, vec, tmp = env
    a, b = _write(tmp / "a.md", "same text"), _write(tmp / "b.md", "same text")
    res = _batch(db, vec, a, b)[0]
    assert remove_document(db, vec, content_hash=res.content_hash) == 1
    assert _stored(db, vec) == []
    assert db.get_documents_by_path(str(b)) == []


# -- interrupted ingests ---------------------------------------------------------
@pytest.mark.parametrize("ingest", [_single, _batch_one])
def test_failed_vector_write_is_repaired_by_the_next_ingest(env, ingest):
    db, vec, tmp = env
    a = _write(tmp / "a.md", "important memory")
    broken = BrokenOnce(vec)
    with pytest.raises(StorageError):
        ingest(db, broken, a)
    assert vec.chunk_rows() == [] and _unindexed(db) == 1

    broken.fixed = True
    assert ingest(db, broken, a).status == "ingested"
    assert _stored(db, vec) == ["important memory"]
    assert _unindexed(db) == 0
    assert ingest(db, broken, a).status == "skipped"


def test_repair_replaces_partial_vectors_and_keeps_tasks(env):
    """Killed after the vectors were written but before that was recorded."""
    db, vec, tmp = env
    a = _write(tmp / "a.md", "important memory")
    with patch.object(DB, "mark_indexed", side_effect=KeyboardInterrupt), \
         pytest.raises(KeyboardInterrupt):
        _single(db, vec, a)
    doc_id = db.list_documents()[0]["doc_id"]
    db.add_tasks([Task(task_id="t1", description="x", source_chunk_id="c", source_doc_id=doc_id)])

    _single(db, vec, a)
    assert _stored(db, vec) == ["important memory"]  # one vector row, not two
    assert [t.task_id for t in db.get_tasks()] == ["t1"]  # the repair keeps the user's tasks


def test_copies_in_one_batch_are_embedded_once(env):
    db, vec, tmp = env
    a, b = _write(tmp / "a.md", "same text"), _write(tmp / "b.md", "same text")
    embedder = HashEmbedder()
    assert [r.status for r in _batch(db, vec, a, b, embedder=embedder)] == ["ingested", "skipped"]
    assert embedder.calls == 1
    assert _unindexed(db) == 0


def test_store_from_an_earlier_version_is_upgraded_in_place(env):
    db, vec, tmp = env
    a = _write(tmp / "a.md", "kept text")
    _single(db, vec, a)
    conn = db.get_connection()
    conn.executescript("DROP TABLE document_paths; DROP TABLE unindexed_documents;")
    conn.close()

    db.init_db()
    assert _single(db, vec, a).status == "skipped"  # not mistaken for an unfinished ingest
    assert _stored(db, vec) == ["kept text"]


# -- H-171: each holder keeps its own type and time ---------------------------------
def _types(db):
    return [(d["path"].rsplit("/", 1)[-1].rsplit("\\", 1)[-1], d["source_type"])
            for d in db.list_documents()]


class _StoredChunksEngine:
    """Search over the real vector store rows: every chunk whose text contains the
    query, so MCP filtering runs on what is actually stored."""

    def __init__(self, vec):
        self.vec = vec

    def search(self, query, time_filter=None, limit=8, **kw):
        from types import SimpleNamespace
        return [SimpleNamespace(chunk_hash=r["id"], doc_hash=r["doc_id"], text=r["text"],
                                score=1.0, signals={})
                for r in self.vec.chunk_rows() if query in r["text"]][:limit]


def _mcp_search(db, vec, expose, query="red"):
    from upii.mcp.config import MCPConfig
    from upii.mcp.service import MCPService
    cfg = MCPConfig(enabled=True)
    cfg.expose_sources = expose
    service = MCPService(mcp_config=cfg, search_engine=_StoredChunksEngine(vec), db=db)
    return [(r["doc_path"].rsplit("/", 1)[-1].rsplit("\\", 1)[-1], r["source"])
            for r in service.search(query)]


@pytest.mark.parametrize("change", ["delete", "edit"])
@pytest.mark.parametrize("order", ["md_first", "txt_first"])
def test_copy_that_takes_over_keeps_its_own_type(env, change, order):
    db, vec, tmp = env
    a, b = _write(tmp / "a.md", "red"), _write(tmp / "b.txt", "red")
    for path in ((a, b) if order == "md_first" else (b, a)):
        _single(db, vec, path)
    if change == "delete":
        a.unlink()
        remove_document(db, vec, path=str(a))
    else:
        _single(db, vec, _write(a, "blue"))
    assert ("b.txt", "txt") in _types(db)
    assert ("b.txt", "md") not in _types(db)
    assert _mcp_search(db, vec, ["md"]) == []
    assert _mcp_search(db, vec, ["txt"]) == [("b.txt", "txt")]
    assert _mcp_search(db, vec, "all") == [("b.txt", "txt")]


def test_forced_ingest_of_a_copy_stores_its_own_type(env):
    db, vec, tmp = env
    a, b = _write(tmp / "a.md", "red"), _write(tmp / "b.txt", "red")
    _single(db, vec, a)
    _single(db, vec, b, force=True)
    assert _types(db) == [("b.txt", "txt")]
    assert _mcp_search(db, vec, ["md"]) == []


def test_copy_that_takes_over_keeps_its_own_first_ingest_time(env):
    db, vec, tmp = env
    a, b = _write(tmp / "a.md", "red"), _write(tmp / "b.txt", "red")
    _single(db, vec, a)
    _single(db, vec, b)
    conn = db.get_connection()
    conn.execute("UPDATE document_paths SET first_ingested_at = '2026-01-02 03:04:05' "
                 "WHERE source_path = ?", (str(b),))
    conn.commit()
    conn.close()
    remove_document(db, vec, path=str(a))
    doc, = db.list_documents()
    assert (doc["source_type"], str(doc["ingestion_time"])) == ("txt", "2026-01-02 03:04:05")


def test_reingesting_a_path_keeps_its_first_ingest_time(env):
    db, vec, tmp = env
    a = _write(tmp / "a.md", "red")
    _single(db, vec, a)
    conn = db.get_connection()
    conn.execute("UPDATE document_paths SET first_ingested_at = '2026-01-02 03:04:05'")
    conn.commit()
    conn.close()
    _single(db, vec, a)
    _single(db, vec, a, force=True)
    conn = db.get_connection()
    try:
        assert conn.execute("SELECT first_ingested_at FROM document_paths").fetchall() == \
            [("2026-01-02 03:04:05",)]
    finally:
        conn.close()


# -- H-171: a copy is checked before the content is left to it ----------------------
def _folder(db, vec, folder):
    return ingest_documents(LocalLoader().load(str(folder)), db, vec, HashEmbedder(),
                            RecursiveChunker())


def _paths(db):
    return sorted(d["path"].rsplit("/", 1)[-1].rsplit("\\", 1)[-1] for d in db.list_documents())


@pytest.mark.parametrize("change", ["delete", "empty", "rename"])
def test_folder_ingest_drops_text_no_live_file_holds(env, change):
    db, vec, tmp = env
    folder = tmp / "notes"
    folder.mkdir()
    a, b = _write(folder / "a.md", "red"), _write(folder / "b.md", "red")
    _folder(db, vec, folder)
    if change == "delete":
        b.unlink()
    elif change == "empty":
        b.write_bytes(b"")
    else:
        b.rename(folder / "c.md")
    _write(a, "blue")
    _folder(db, vec, folder)
    _folder(db, vec, folder)
    if change == "rename":
        assert _stored(db, vec) == ["blue", "red"]
        assert _paths(db) == ["a.md", "c.md"]
        assert _mcp_search(db, vec, "all") == [("c.md", "md")]
    else:
        assert _stored(db, vec) == ["blue"]
        assert _paths(db) == ["a.md"]
        assert _mcp_search(db, vec, "all") == []


def test_copy_outside_a_partial_folder_scan_keeps_the_text(env):
    db, vec, tmp = env
    one, two = tmp / "one", tmp / "two"
    one.mkdir()
    two.mkdir()
    a, b = _write(one / "a.md", "red"), _write(two / "b.md", "red")
    _folder(db, vec, one)
    _folder(db, vec, two)
    _write(a, "blue")
    _folder(db, vec, one)  # two/ is not scanned; b still holds red on disk
    assert _stored(db, vec) == ["blue", "red"]
    assert _mcp_search(db, vec, "all") == [("b.md", "md")]


def _connector_doc(path, source_type, text):
    from datetime import datetime
    from upii.core.types import Document
    return Document(path=path, content_hash=hashlib.sha256(text.encode()).hexdigest(),
                    content=text, created_at=datetime.now(), source_type=source_type,
                    metadata={})


@pytest.mark.parametrize("suffix,source_type", [
    ("inbox.mbox#msg-1", "email"),
    ("work.ics#event-7", "calendar"),
    ("work.ics#event-8", "ics"),          # a calendar event read as its file's type
    ("feed#item", "md"),
    ("archive-message-1", "email"),       # a connector item by source type alone
])
def test_connector_item_is_never_dropped_by_the_disk_check(env, suffix, source_type):
    db, vec, tmp = env
    a = _write(tmp / "a.md", "red")
    _single(db, vec, a)
    doc = _connector_doc(str(tmp / suffix), source_type, "red")
    doc.content_hash = _docs(a)[0].content_hash  # the same stored content
    ingest_document(doc, db, vec, HashEmbedder(), RecursiveChunker())
    a.unlink()
    remove_document(db, vec, path=str(a))
    assert _stored(db, vec) == ["red"]
    assert _paths(db) == [suffix]


def test_copy_that_cannot_be_read_is_kept_with_a_warning(env, caplog):
    db, vec, tmp = env
    a, b = _write(tmp / "a.md", "red"), _write(tmp / "b.md", "red")
    _single(db, vec, a)
    _single(db, vec, b)
    real_open = open

    def guarded_open(path, *args, **kwargs):
        if str(path) == str(b):
            raise PermissionError(13, "Permission denied", str(b))
        return real_open(path, *args, **kwargs)

    with patch("builtins.open", guarded_open):
        _single(db, vec, _write(a, "blue"))
    assert _stored(db, vec) == ["blue", "red"]
    assert _paths(db) == ["a.md", "b.md"]
    assert "could not check" in caplog.text


def test_reused_bytes_under_another_path_do_not_revive_a_removed_copy(env):
    db, vec, tmp = env
    a, b = _write(tmp / "a.md", "red"), _write(tmp / "b.md", "red")
    res = _batch(db, vec, a, b)[0]
    assert remove_document(db, vec, content_hash=res.content_hash) == 1
    c = _write(tmp / "c.md", "red")
    _single(db, vec, c)
    c.unlink()
    remove_document(db, vec, path=str(c))
    assert _stored(db, vec) == []  # b's old record does not keep the text
    assert db.list_documents() == []


def test_each_path_holds_exactly_one_content(env):
    db, vec, tmp = env
    a, b, c = (_write(tmp / n, "red") for n in ("a.md", "b.md", "c.md"))
    _batch(db, vec, a, b, c)
    _single(db, vec, _write(b, "blue"))
    _single(db, vec, c, force=True)
    conn = db.get_connection()
    try:
        rows = conn.execute("SELECT source_path, COUNT(*) FROM document_paths "
                            "GROUP BY source_path").fetchall()
    finally:
        conn.close()
    assert sorted(n for _, n in rows) == [1, 1, 1]


# -- H-171: repair keeps the user's tasks -------------------------------------------
def _tasks(db):
    return sorted((t.description, t.status) for t in db.get_tasks())


def _extract(db, results):
    from upii.analysis.nlp import TaskExtractor
    for r in results:
        db.add_tasks(TaskExtractor().extract(r.chunks or []))


def test_repair_keeps_a_completed_task(env):
    db, vec, tmp = env
    a = _write(tmp / "a.md", "TODO: test task")
    _extract(db, [_single(db, vec, a)])
    task, = db.get_tasks()
    db.update_task_status(task.task_id, "done")
    broken = BrokenOnce(vec)
    with pytest.raises(StorageError):
        _single(db, broken, a, force=True)
    broken.fixed = True
    _extract(db, [_single(db, broken, a)])
    assert _tasks(db) == [("test task", "done")]


def test_repair_after_a_failed_batch_flush_adds_no_task_twice(env):
    db, vec, tmp = env
    a = _write(tmp / "a.md", "TODO: first task\nTODO: first task\nTODO: other task")
    broken = BrokenOnce(vec)
    with pytest.raises(StorageError):
        # The batch callback stores the tasks before the failing flush.
        ingest_documents(_docs(a), db, broken, HashEmbedder(), RecursiveChunker(),
                         on_result=lambda r: _extract(db, [r]))
    first = [t for t in db.get_tasks() if t.description == "first task"]
    db.update_task_status(first[0].task_id, "done")
    broken.fixed = True
    _extract(db, _batch(db, broken, a))
    assert _stored(db, vec) == [_docs(a)[0].content]
    assert _tasks(db) == [("first task", "done"), ("first task", "pending"),
                          ("other task", "pending")]


def test_repeated_line_gives_both_tasks_on_first_ingest_and_after_repair(env):
    db, vec, tmp = env
    a = _write(tmp / "a.md", "TODO: water plants\nTODO: water plants")
    broken = BrokenOnce(vec)
    with pytest.raises(StorageError):
        ingest_documents(_docs(a), db, broken, HashEmbedder(), RecursiveChunker(),
                         on_result=lambda r: _extract(db, [r]))
    assert _tasks(db) == [("water plants", "pending")] * 2
    broken.fixed = True
    _extract(db, _batch(db, broken, a))
    assert _tasks(db) == [("water plants", "pending")] * 2

    b = _write(tmp / "b.md", "TODO: feed cat\nTODO: feed cat")
    _extract(db, [_single(db, vec, b)])
    assert _tasks(db).count(("feed cat", "pending")) == 2


def test_forced_reingest_does_not_duplicate_tasks(env):
    db, vec, tmp = env
    a = _write(tmp / "a.md", "TODO: call bank")
    _extract(db, [_single(db, vec, a)])
    _extract(db, [_single(db, vec, a, force=True)])
    assert _tasks(db) == [("call bank", "pending")]


# -- H-171: schema ---------------------------------------------------------------
def test_schema_is_the_two_approved_tables_without_extra_indexes(env):
    db, _, _ = env
    conn = db.get_connection()
    try:
        columns = {t: [(c[1], c[2], c[3], c[5]) for c in conn.execute(f"PRAGMA table_info({t})")]
                   for t in ("document_paths", "unindexed_documents")}
        indexes = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index' AND sql IS NOT NULL "
            "AND tbl_name IN ('document_paths', 'unindexed_documents')").fetchall()
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
    finally:
        conn.close()
    assert columns == {
        "document_paths": [("source_path", "TEXT", 0, 1), ("content_hash", "TEXT", 1, 0),
                           ("source_type", "TEXT", 1, 0), ("first_ingested_at", "TIMESTAMP", 1, 0)],
        "unindexed_documents": [("doc_id", "TEXT", 0, 1)],
    }
    assert indexes == []
    assert "document_aliases" not in names and "idx_aliases_doc" not in names


def test_store_from_an_earlier_version_records_each_document_path(env):
    db, vec, tmp = env
    a, b = _write(tmp / "a.md", "red"), _write(tmp / "b.txt", "blue")
    _batch(db, vec, a, b)
    conn = db.get_connection()
    conn.executescript("DROP TABLE document_paths; DROP TABLE unindexed_documents;")
    conn.close()
    db.init_db()
    conn = db.get_connection()
    try:
        rows = sorted(conn.execute("SELECT source_path, source_type FROM document_paths"))
    finally:
        conn.close()
    assert rows == [(str(a), "md"), (str(b), "txt")]
    c = _write(tmp / "c.md", "red")
    _single(db, vec, c)
    remove_document(db, vec, path=str(a))
    assert _paths(db) == ["b.txt", "c.md"]


# -- a copy whose folder is offline or locked is kept -------------------------------
def _lock(folder):
    folder.chmod(0o000)


def _unlock(folder):
    folder.chmod(0o755)


def _take_offline(folder):
    folder.rename(folder.with_name("away"))


def _bring_back(folder):
    folder.with_name("away").rename(folder)


_locking_works = pytest.mark.skipif(
    os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="folder permissions do not lock out this user")


@pytest.mark.parametrize("unavailable,restore", [
    pytest.param(_lock, _unlock, marks=_locking_works, id="locked"),
    pytest.param(_take_offline, _bring_back, id="offline"),
])
def test_copy_in_an_unavailable_folder_keeps_its_text_and_tasks(env, caplog, unavailable, restore):
    db, vec, tmp = env
    one, two = tmp / "one", tmp / "two"
    one.mkdir()
    two.mkdir()
    a = _write(one / "a.md", "TODO: call bank")
    b = _write(two / "b.txt", "TODO: call bank")
    _extract(db, [_single(db, vec, a)])
    _single(db, vec, b)
    task, = db.get_tasks()
    db.update_task_status(task.task_id, "done")

    unavailable(one)
    try:
        _single(db, vec, _write(b, "blue"))
    finally:
        restore(one)

    assert _stored(db, vec) == ["TODO: call bank", "blue"]
    assert _paths(db) == ["a.md", "b.txt"]
    assert _mcp_search(db, vec, ["md"], query="call bank") == [("a.md", "md")]
    _extract(db, [_single(db, vec, a)])
    assert _tasks(db) == [("call bank", "done")]
    assert "could not check" in caplog.text


def test_copy_whose_whole_folder_was_deleted_stays_searchable(env, caplog):
    import shutil
    db, vec, tmp = env
    one = tmp / "one"
    one.mkdir()
    a, b = _write(one / "a.md", "red"), _write(tmp / "b.txt", "red")
    _single(db, vec, a)
    _single(db, vec, b)
    shutil.rmtree(one)
    _single(db, vec, _write(b, "blue"))
    # The folder cannot be told apart from one that is offline, so a's text is kept.
    assert _stored(db, vec) == ["blue", "red"]
    assert _paths(db) == ["a.md", "b.txt"]
    assert "could not check" in caplog.text


def test_copy_replaced_by_a_folder_is_dropped(env):
    db, vec, tmp = env
    a, b = _write(tmp / "a.md", "red"), _write(tmp / "b.txt", "red")
    _single(db, vec, a)
    _single(db, vec, b)
    a.unlink()
    a.mkdir()
    _single(db, vec, _write(b, "blue"))
    assert _stored(db, vec) == ["blue"]
    assert _paths(db) == ["b.txt"]


# -- the first start after an upgrade can be interrupted ----------------------------
_EXIT_DURING_FILL = r"""
import os, sqlite3, sys
from unittest.mock import patch

real_connect = sqlite3.connect

def connect(*args, **kwargs):
    conn = real_connect(*args, **kwargs)
    def trace(sql):
        if sql.lstrip().upper().startswith("INSERT OR IGNORE INTO DOCUMENT_PATHS"):
            os._exit(77)
    conn.set_trace_callback(trace)
    return conn

sqlite3.connect = connect
with patch("upii.core.config.config.db_path", sys.argv[1]):
    from upii.storage.db import DB
    DB().init_db()
"""


def test_interrupted_first_start_fills_the_path_table_on_the_next(env):
    import subprocess
    import sys
    import upii
    db, vec, tmp = env
    a = _write(tmp / "a.md", "red")
    _single(db, vec, a)
    conn = db.get_connection()
    conn.executescript("DROP TABLE document_paths; DROP TABLE unindexed_documents;")
    conn.close()

    src = os.path.dirname(os.path.dirname(upii.__file__))
    child_env = dict(os.environ)
    child_env["PYTHONPATH"] = os.pathsep.join(
        p for p in (src, child_env.get("PYTHONPATH")) if p)
    done = subprocess.run([sys.executable, "-c", _EXIT_DURING_FILL, db.path],
                          env=child_env, capture_output=True, text=True, timeout=120)
    assert done.returncode == 77, done.stderr  # stopped while filling the table

    db.init_db()

    def rows():
        conn = db.get_connection()
        try:
            return sorted(conn.execute("SELECT source_path, source_type FROM document_paths"))
        finally:
            conn.close()

    assert rows() == [(str(a), "md")]
    db.init_db()
    assert rows() == [(str(a), "md")]

    b = _write(tmp / "b.txt", "red")
    _single(db, vec, b)
    _single(db, vec, _write(b, "blue"))
    assert _stored(db, vec) == ["blue", "red"]
    assert _paths(db) == ["a.md", "b.txt"]
