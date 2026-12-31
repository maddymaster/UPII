"""Editing, copying and interrupted ingests never leave stale, lost or unsearchable memory.

Real SQLite and LanceDB in tmp_path, a deterministic hash embedder, no model.
"""
import hashlib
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


def test_repair_replaces_partial_vectors_and_tasks(env):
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
    assert db.get_tasks() == []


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
    conn.executescript("DROP TABLE document_aliases; DROP TABLE unindexed_documents;")
    conn.close()

    db.init_db()
    assert _single(db, vec, a).status == "skipped"  # not mistaken for an unfinished ingest
    assert _stored(db, vec) == ["kept text"]
