"""T-102: upgrading existing stores.

Step A, automatic: DB.init_db() rebuilds ``chunks`` keyed by (chunk_id, doc_id), and
``tasks`` with a matching foreign key, in one transaction, recorded as version 1 in
``schema_migrations``. Every row is copied; nothing is removed.

Step B, explicit: ``repair_chunk_links(db, vector_store)`` (CLI: ``upii repair-chunks``)
adds the SQLite rows that old stores lost, from the vector rows of documents that still
exist. Their position was never stored: chunk_index = -1, offsets NULL.

Names this file relies on (set in the build): ``upii.storage.db.CHUNKS_V1_STEPS`` (the
migration's SQL statements, patched to inject a failure) and
``upii.ingestion.pipeline.repair_chunk_links``.
"""
import hashlib
import sqlite3
import threading
from unittest.mock import patch

import pytest

from upii.analysis.embeddings import Embedder
from upii.storage.db import DB
from upii.storage.vector import LocalVectorStore

from test_shared_chunks import (FakeModel, SHARED_CHUNK, SIZE, OVERLAP, _ab, _doc_id,  # noqa: F401
                                _shared_ids, _sqlite_rows, _vector_rows)

# The tables as they are before T-102 (copied from db.py at 404de71).
OLD_SCHEMA = [
    """CREATE TABLE documents (
        doc_id TEXT PRIMARY KEY, source_path TEXT NOT NULL, source_type TEXT NOT NULL,
        created_at DATETIME, modified_at DATETIME,
        ingestion_time DATETIME DEFAULT CURRENT_TIMESTAMP,
        content_hash TEXT NOT NULL UNIQUE, metadata JSON)""",
    """CREATE TABLE chunks (
        chunk_id TEXT PRIMARY KEY, doc_id TEXT NOT NULL, chunk_index INTEGER NOT NULL,
        text TEXT NOT NULL, token_count INTEGER, start_offset INTEGER, end_offset INTEGER,
        FOREIGN KEY(doc_id) REFERENCES documents(doc_id) ON DELETE CASCADE)""",
    "CREATE INDEX idx_chunks_doc ON chunks(doc_id)",
    """CREATE TABLE tasks (
        task_id TEXT PRIMARY KEY, description TEXT NOT NULL, status TEXT DEFAULT 'pending',
        source_chunk_id TEXT, source_doc_id TEXT,
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY(source_chunk_id) REFERENCES chunks(chunk_id) ON DELETE CASCADE)""",
]


@pytest.fixture
def old_store(tmp_path, monkeypatch):
    """A pre-T-102 upii.db with 2 documents, 3 chunk rows and 1 task."""
    path = tmp_path / "upii.db"
    conn = sqlite3.connect(path)
    for s in OLD_SCHEMA:
        conn.execute(s)
    conn.executemany("INSERT INTO documents (doc_id, source_path, source_type, content_hash) "
                     "VALUES (?, ?, 'md', ?)", [("da", "/n/a.md", "ha"), ("db", "/n/b.md", "hb")])
    conn.executemany("INSERT INTO chunks VALUES (?, ?, ?, ?, 0, ?, ?)",
                     [("c1", "da", 0, "one", 0, 3), ("c2", "db", 0, "two", 0, 3),
                      ("cs", "db", 1, "shared", 3, 9)])
    conn.execute("INSERT INTO tasks (task_id, description, source_chunk_id, source_doc_id) "
                 "VALUES ('t1', 'call Ann', 'c1', 'da')")
    conn.commit()
    conn.close()
    monkeypatch.setattr("upii.core.config.config.db_path", str(path))
    return path


def _rows(path, sql):
    conn = sqlite3.connect(path)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def _chunk_pk(path):
    return [r[1] for r in sorted((r for r in _rows(path, "PRAGMA table_info(chunks)") if r[5]),
                                 key=lambda r: r[5])]


ALL_CHUNKS = "SELECT chunk_id, doc_id, chunk_index, text, start_offset, end_offset FROM chunks ORDER BY chunk_id"


# -- step A: schema migration ---------------------------------------------------------
def test_new_store_has_the_composite_key(tmp_path, monkeypatch):
    monkeypatch.setattr("upii.core.config.config.db_path", str(tmp_path / "new.db"))
    DB().init_db()
    assert _chunk_pk(tmp_path / "new.db") == ["chunk_id", "doc_id"]


def test_old_store_is_migrated_with_every_row_kept(old_store):
    before = _rows(old_store, ALL_CHUNKS)
    DB().init_db()
    assert _chunk_pk(old_store) == ["chunk_id", "doc_id"]
    assert _rows(old_store, ALL_CHUNKS) == before
    assert _rows(old_store, "SELECT version FROM schema_migrations") == [(1,)]
    assert _rows(old_store, "SELECT task_id, source_chunk_id, source_doc_id FROM tasks") == \
        [("t1", "c1", "da")]
    fks = {(r[2], r[3], r[4]) for r in _rows(old_store, "PRAGMA foreign_key_list(tasks)")}
    assert fks == {("chunks", "source_chunk_id", "chunk_id"), ("chunks", "source_doc_id", "doc_id")}
    assert ("idx_chunks_doc",) in _rows(old_store, "SELECT name FROM sqlite_master WHERE type='index'")


def test_migrated_store_accepts_a_second_owner(old_store):
    DB().init_db()
    conn = sqlite3.connect(old_store)
    conn.execute("INSERT INTO chunks VALUES ('cs', 'da', 2, 'shared', 0, 9, 15)")
    conn.commit()
    conn.close()
    assert _rows(old_store, "SELECT doc_id FROM chunks WHERE chunk_id='cs' ORDER BY doc_id") == \
        [("da",), ("db",)]


def test_migration_runs_once(old_store):
    # Also passes before T-102 (nothing to migrate); it guards the version check.
    DB().init_db()
    snapshot = _rows(old_store, "SELECT sql FROM sqlite_master ORDER BY name")
    applied = _rows(old_store, "SELECT version, applied_at FROM schema_migrations")
    DB().init_db()
    assert _rows(old_store, "SELECT sql FROM sqlite_master ORDER BY name") == snapshot
    assert _rows(old_store, "SELECT version, applied_at FROM schema_migrations") == applied


def test_a_failed_migration_rolls_back_completely(old_store):
    import upii.storage.db as dbmod
    before_rows = _rows(old_store, ALL_CHUNKS)
    before_schema = _rows(old_store, "SELECT name, sql FROM sqlite_master "
                                     "WHERE name IN ('chunks', 'tasks', 'idx_chunks_doc') ORDER BY name")
    steps = list(dbmod.CHUNKS_V1_STEPS)
    broken = steps[:-1] + ["SELECT no_such_column FROM chunks"] + steps[-1:]
    with patch.object(dbmod, "CHUNKS_V1_STEPS", broken), pytest.raises(Exception):
        DB().init_db()
    assert _rows(old_store, ALL_CHUNKS) == before_rows
    assert _rows(old_store, "SELECT name, sql FROM sqlite_master "
                            "WHERE name IN ('chunks', 'tasks', 'idx_chunks_doc') ORDER BY name") == before_schema
    assert not _rows(old_store, "SELECT name FROM sqlite_master WHERE name LIKE '%_new'")
    assert _rows(old_store, "SELECT COUNT(*) FROM schema_migrations WHERE version = 1") == [(0,)]
    DB().init_db()  # and a later start still migrates
    assert _chunk_pk(old_store) == ["chunk_id", "doc_id"]


def test_two_processes_starting_at_once_migrate_once(old_store):
    before = _rows(old_store, ALL_CHUNKS)
    gate, errors = threading.Barrier(2), []

    def start():
        try:
            gate.wait()
            DB().init_db()
        except Exception as e:  # collected and asserted on below
            errors.append(e)
    threads = [threading.Thread(target=start) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert _rows(old_store, "SELECT COUNT(*) FROM schema_migrations WHERE version = 1") == [(1,)]
    assert _rows(old_store, ALL_CHUNKS) == before


# -- step B: repair -------------------------------------------------------------------------
@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(Embedder, "_instance", FakeModel())
    with patch("upii.core.config.config.db_path", str(tmp_path / "upii.db")), \
         patch("upii.core.config.config.vector_store_path", str(tmp_path / "vectors")):
        db = DB()
        db.init_db()
        yield db, LocalVectorStore(), tmp_path


def _exec(db, sql, args=()):
    conn = db.get_connection()
    try:
        conn.execute(sql, args)
        conn.commit()
    finally:
        conn.close()


def _damage_like_before_t102(db, ida, idb):
    """Reproduce both kinds of old damage: A's shared rows lost to B (last owner wins),
    and B's own rows gone while B's vectors remain (the "delete B" case, roles swapped)."""
    shared = _shared_ids()
    q = ",".join("?" * len(shared))
    _exec(db, f"DELETE FROM chunks WHERE doc_id = ? AND chunk_id IN ({q})", (ida, *shared))
    _exec(db, "DELETE FROM chunks WHERE doc_id = ? AND chunk_id NOT IN (" + q + ")", (idb, *shared))


def test_repair_adds_the_lost_rows_from_the_vectors(env):
    from upii.ingestion.pipeline import repair_chunk_links
    db, vec, tmp, a, b, ida, idb = _ab(env)
    expected = _sqlite_rows(db)
    _damage_like_before_t102(db, ida, idb)
    damaged = _sqlite_rows(db)
    assert damaged != expected
    report = repair_chunk_links(db, vec)
    assert _sqlite_rows(db) == expected == _vector_rows(vec)
    total = lambda rows: sum(len(v) for v in rows.values())  # noqa: E731
    assert report == {"added": total(expected) - total(damaged), "orphans": 0}


def test_repaired_rows_carry_no_position_and_the_vector_text(env):
    from upii.ingestion.pipeline import repair_chunk_links
    db, vec, tmp, a, b, ida, idb = _ab(env)
    _damage_like_before_t102(db, ida, idb)
    repair_chunk_links(db, vec)
    cid = hashlib.sha256(f"{SIZE}:{OVERLAP}:{SHARED_CHUNK}".encode()).hexdigest()
    conn = db.get_connection()
    try:
        row = conn.execute("SELECT chunk_index, start_offset, end_offset, text FROM chunks "
                           "WHERE chunk_id = ? AND doc_id = ?", (cid, ida)).fetchone()
    finally:
        conn.close()
    assert row == (-1, None, None, SHARED_CHUNK)


def test_repair_twice_adds_nothing(env):
    from upii.ingestion.pipeline import repair_chunk_links
    db, vec, tmp, a, b, ida, idb = _ab(env)
    _damage_like_before_t102(db, ida, idb)
    repair_chunk_links(db, vec)
    assert repair_chunk_links(db, vec) == {"added": 0, "orphans": 0}


def test_repair_reports_orphan_vectors_and_deletes_nothing(env):
    from upii.ingestion.pipeline import repair_chunk_links
    db, vec, tmp, a, b, ida, idb = _ab(env)
    n_vectors = vec.count()
    _exec(db, "DELETE FROM chunks WHERE doc_id = ?", (ida,))
    _exec(db, "DELETE FROM documents WHERE doc_id = ?", (ida,))
    report = repair_chunk_links(db, vec)
    assert report["added"] == 0
    assert report["orphans"] == len(_vector_rows(vec)[ida])
    assert vec.count() == n_vectors
    assert ida not in _sqlite_rows(db)


def test_a_repaired_store_deletes_cleanly(env):
    # After repair, deleting B leaves A complete and the two stores agreeing.
    from upii.ingestion.pipeline import remove_document, repair_chunk_links
    db, vec, tmp, a, b, ida, idb = _ab(env)
    _damage_like_before_t102(db, ida, idb)
    repair_chunk_links(db, vec)
    remove_document(db, vec, path=str(b))
    assert _sqlite_rows(db) == _vector_rows(vec)
    assert _shared_ids() <= _sqlite_rows(db)[ida]


def test_repair_chunks_command(env, monkeypatch):
    from typer.testing import CliRunner

    from upii.cli import app
    db, vec, tmp, a, b, ida, idb = _ab(env)
    monkeypatch.chdir(tmp)  # the CLI writes upii.log to the current folder
    _damage_like_before_t102(db, ida, idb)
    result = CliRunner().invoke(app, ["repair-chunks"])
    assert result.exit_code == 0, result.output
    assert "added" in result.output.lower()
    assert _sqlite_rows(db) == _vector_rows(vec)
