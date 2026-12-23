"""T-102: shared chunks, one owner per document.

Two documents that share byte-identical chunk text get the same chunk id (the id is a
hash of size, overlap and text only). Before T-102, SQLite kept one chunks row per id,
owned by the document ingested last, so deleting that document dropped text the other
one still held; the cited document came from LanceDB row order; and copies of one id
could fill the whole candidate pool.

Real SQLite and LanceDB in tmp_path, a deterministic hash embedder, no model.
Every test here fails on the code before T-102.
"""
import hashlib
from unittest.mock import patch

import numpy as np
import pytest

from upii.analysis.embeddings import Embedder
from upii.ingestion.chunker import RecursiveChunker
from upii.ingestion.loader import LocalLoader
from upii.ingestion.pipeline import ingest_document, remove_document
from upii.storage.db import DB
from upii.storage.vector import LocalVectorStore

SEMANTIC = {"semantic": 1.0, "temporal": 0.0, "relational": 0.0}
SIZE, OVERLAP = 1000, 200


class FakeModel:
    """8-d unit vectors from a hash of the text: identical text, identical vector."""

    def _vec(self, text):
        d = hashlib.sha256(text.encode("utf-8")).digest()
        v = np.array([d[i] / 255.0 for i in range(8)])
        return v / np.linalg.norm(v)

    def encode(self, texts, **_):
        if isinstance(texts, str):
            return self._vec(texts)
        return np.array([self._vec(t) for t in texts])


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(Embedder, "_instance", FakeModel())
    with patch("upii.core.config.config.db_path", str(tmp_path / "upii.db")), \
         patch("upii.core.config.config.vector_store_path", str(tmp_path / "vectors")):
        db = DB()
        db.init_db()
        yield db, LocalVectorStore(), tmp_path


# -- corpus ----------------------------------------------------------------------
def _filler(tag, n):
    return "".join(f"<{tag} {i:04d}> the lighthouse keeper logs the tide and the weather. "
                   for i in range(n))


# 2,400 shared characters, then text of each document's own. With 1000/200 windows the
# chunks at 0 and 800 lie wholly inside the shared prefix: 2 byte-identical chunks.
SHARED = (_filler("shared", 60))[:2400]
SHARED_CHUNK = SHARED[:SIZE]
DOC_A = SHARED + _filler("only-a", 30)
DOC_B = SHARED + _filler("only-b", 30)


def _write(path, text):
    path.write_text(text, encoding="utf-8")
    return path


def _ingest(db, vec, path):
    doc = next(iter(LocalLoader().load(str(path))))
    return ingest_document(doc, db, vec, Embedder(), RecursiveChunker(SIZE, OVERLAP))


def _doc_id(db, path):
    conn = db.get_connection()
    try:
        return conn.execute("SELECT doc_id FROM documents WHERE source_path = ?",
                            (str(path),)).fetchone()[0]
    finally:
        conn.close()


def _sqlite_rows(db):
    """{doc_id: set(chunk_id)} from SQLite."""
    conn = db.get_connection()
    try:
        out = {}
        for chunk_id, doc_id in conn.execute("SELECT chunk_id, doc_id FROM chunks"):
            out.setdefault(doc_id, set()).add(chunk_id)
        return out
    finally:
        conn.close()


def _vector_rows(vec):
    """{doc_id: set(chunk_id)} from LanceDB."""
    table = vec._get_table()
    out = {}
    if table is None:
        return out
    t = table.to_arrow()
    for chunk_id, doc_id in zip(t.column("id").to_pylist(), t.column("doc_id").to_pylist()):
        out.setdefault(doc_id, set()).add(chunk_id)
    return out


def _shared_ids():
    from datetime import datetime

    from upii.core.types import Document
    chunks = RecursiveChunker(SIZE, OVERLAP)

    def ids(text):
        d = Document(path="x", content=text, content_hash=hashlib.sha256(text.encode()).hexdigest(),
                     created_at=datetime(2026, 1, 1), doc_id="x")
        return [c.chunk_hash for c in chunks.chunk(d)]
    return set(ids(DOC_A)) & set(ids(DOC_B))


def _cited(query=SHARED_CHUNK, limit=5, **kw):
    from upii.analysis.rehydration import ContextRehydrator
    ranked = ContextRehydrator().rehydrate(query, limit=limit, weights=SEMANTIC, **kw)
    return ranked


def _cited_doc_for(chunk_text=SHARED_CHUNK):
    target = hashlib.sha256(f"{SIZE}:{OVERLAP}:{chunk_text}".encode("utf-8")).hexdigest()
    hits = [r for r in _cited(chunk_text) if r.chunk_hash == target]
    assert len(hits) == 1, "the shared chunk must appear exactly once"
    return hits[0].doc_hash


def _set_ingestion_time(db, doc_id, when):
    conn = db.get_connection()
    try:
        conn.execute("UPDATE documents SET ingestion_time = ? WHERE doc_id = ?", (when, doc_id))
        conn.commit()
    finally:
        conn.close()


def _put_first(vec, doc_id):
    """Rewrite the vector table so ``doc_id``'s rows come first (the row order a
    first-hit rule would follow)."""
    table = vec._get_table()
    rows = table.to_arrow().to_pylist()
    for d in {r["doc_id"] for r in rows}:
        vec.delete(d)
    table.add([r for r in rows if r["doc_id"] == doc_id] + [r for r in rows if r["doc_id"] != doc_id])
    assert vec._get_table().to_arrow().to_pylist()[0]["doc_id"] == doc_id


# -- 1. ownership ------------------------------------------------------------------
@pytest.mark.parametrize("order", ["ab", "ba"])
def test_both_documents_keep_their_own_rows(env, order):
    db, vec, tmp = env
    a, b = _write(tmp / "docA.md", DOC_A), _write(tmp / "docB.md", DOC_B)
    for p in (a, b) if order == "ab" else (b, a):
        _ingest(db, vec, p)
    ida, idb = _doc_id(db, a), _doc_id(db, b)
    rows = _sqlite_rows(db)
    assert _shared_ids() <= rows[ida] and _shared_ids() <= rows[idb]
    assert rows == _vector_rows(vec)  # SQLite and LanceDB agree, per document


def test_each_document_keeps_its_own_position_for_a_shared_chunk(env):
    db, vec, tmp = env
    # B holds the shared text later in the file than A does.
    a = _write(tmp / "docA.md", DOC_A)
    b = _write(tmp / "docB.md", _filler("lead-b", 13)[:800] + DOC_B)
    _ingest(db, vec, a)
    _ingest(db, vec, b)
    conn = db.get_connection()
    try:
        cid = hashlib.sha256(f"{SIZE}:{OVERLAP}:{SHARED_CHUNK}".encode()).hexdigest()
        idx = dict(conn.execute("SELECT doc_id, chunk_index FROM chunks WHERE chunk_id = ?",
                                (cid,)).fetchall())
    finally:
        conn.close()
    assert idx == {_doc_id(db, a): 0, _doc_id(db, b): 1}


# -- 2. deletes and edits ------------------------------------------------------------
def _ab(env, last="b"):
    """Ingest docA and docB; ``last`` is ingested second (the pre-T-102 SQLite owner)."""
    assert len(_shared_ids()) == 2  # the corpus really shares two chunks
    db, vec, tmp = env
    a, b = _write(tmp / "docA.md", DOC_A), _write(tmp / "docB.md", DOC_B)
    for p in (a, b) if last == "b" else (b, a):
        _ingest(db, vec, p)
    return db, vec, tmp, a, b, _doc_id(db, a), _doc_id(db, b)


def test_delete_a_keeps_b(env):
    # A ingested last, so before T-102 A owned the shared rows and took them with it.
    db, vec, tmp, a, b, ida, idb = _ab(env, last="a")
    remove_document(db, vec, path=str(a))
    rows = _sqlite_rows(db)
    assert set(rows) == {idb} and _shared_ids() <= rows[idb]
    assert rows == _vector_rows(vec)
    assert _cited_doc_for() == idb


def test_delete_b_keeps_shared_chunks_that_a_still_holds(env):
    # The bug H-103 measured: B owned the shared rows, so deleting B dropped them.
    db, vec, tmp, a, b, ida, idb = _ab(env)
    removed = remove_document(db, vec, path=str(b))
    rows = _sqlite_rows(db)
    assert set(rows) == {ida} and _shared_ids() <= rows[ida]
    assert len(rows[ida]) == len(_vector_rows(vec)[ida])
    assert rows == _vector_rows(vec)
    assert _cited_doc_for() == ida
    assert removed >= 1


@pytest.mark.parametrize("edited", ["a", "b"])
def test_edit_removes_only_that_documents_rows(env, edited):
    db, vec, tmp, a, b, ida, idb = _ab(env, last=edited)  # edit the pre-T-102 owner
    path, other = (a, idb) if edited == "a" else (b, ida)
    _write(path, _filler("rewritten-" + edited, 40))  # no shared text any more
    _ingest(db, vec, path)
    rows = _sqlite_rows(db)
    assert _shared_ids() <= rows[other]
    new_id = _doc_id(db, path)
    assert not (_shared_ids() & rows[new_id])
    assert rows == _vector_rows(vec)
    assert _cited_doc_for() == other


# -- 3. stable citation order ------------------------------------------------------------
def test_earliest_ingested_document_is_cited_not_the_first_vector_row(env):
    db, vec, tmp, a, b, ida, idb = _ab(env)  # A's vector rows were written first
    _set_ingestion_time(db, ida, "2026-12-02 10:00:00")
    _set_ingestion_time(db, idb, "2026-12-01 10:00:00")
    assert _cited_doc_for() == idb


def test_doc_id_breaks_an_ingestion_time_tie(env):
    db, vec, tmp, a, b, ida, idb = _ab(env)
    for d in (ida, idb):
        _set_ingestion_time(db, d, "2026-12-01 10:00:00")
    _put_first(vec, max(ida, idb))
    assert _cited_doc_for() == min(ida, idb)


def test_citation_does_not_depend_on_vector_row_order(env):
    db, vec, tmp, a, b, ida, idb = _ab(env)
    for d in (ida, idb):
        _set_ingestion_time(db, d, "2026-12-01 10:00:00")
    before = _cited_doc_for()
    # Rewrite the rows so the other document's copies come first in the table.
    table = vec._get_table()
    rows = table.to_arrow().to_pylist()
    first = rows[0]["doc_id"]
    vec.delete(ida)
    vec.delete(idb)
    reordered = [r for r in rows if r["doc_id"] != first] + [r for r in rows if r["doc_id"] == first]
    table.add(reordered)
    assert vec._get_table().to_arrow().to_pylist()[0]["doc_id"] != first
    assert _cited_doc_for() == before


def test_citation_is_unchanged_by_maintenance(env):
    db, vec, tmp, a, b, ida, idb = _ab(env)  # A's rows first
    _set_ingestion_time(db, ida, "2026-12-02 10:00:00")
    _set_ingestion_time(db, idb, "2026-12-01 10:00:00")
    assert _cited_doc_for() == idb
    vec.run_maintenance()
    assert _cited_doc_for() == idb


def test_without_a_sqlite_row_the_lowest_vector_doc_id_is_cited(env):
    # A store not yet repaired: the vector rows exist, the SQLite rows do not.
    db, vec, tmp, a, b, ida, idb = _ab(env)
    conn = db.get_connection()
    try:
        conn.execute("DELETE FROM chunks")
        conn.commit()
    finally:
        conn.close()
    _put_first(vec, max(ida, idb))
    assert _cited_doc_for() == min(ida, idb)


# -- 4. pool crowding ----------------------------------------------------------------------
def _crowded(env, copies=50):
    db, vec, tmp = env
    for i in range(copies):
        _ingest(db, vec, _write(tmp / f"copy{i:03d}.md", SHARED_CHUNK + _filler(f"own-{i}", 14)))
    return db, vec


def test_copies_of_one_chunk_do_not_crowd_out_other_results(env):
    _crowded(env)
    ranked = _cited(limit=10)
    assert len(ranked) == 10
    assert len({r.chunk_hash for r in ranked}) == 10


def test_crowding_with_a_time_filter(env):
    _crowded(env)
    ranked = _cited(limit=10, time_filter="last_week")
    assert len(ranked) == 10


def test_every_distinct_round_keeps_the_time_filter(env):
    db, vec = _crowded(env, copies=45)
    tmp = env[2]
    for i in range(60):
        _ingest(db, vec, _write(tmp / f"old{i:03d}.md", _filler(f"old-{i}", 2)))
    # Backdate the old documents' rows by a year.
    table = vec._get_table()
    rows = table.to_arrow().to_pylist()
    old = [r for r in rows if "<old-" in r["text"]]
    for d in {r["doc_id"] for r in old}:
        vec.delete(d)
    table.add([dict(r, timestamp="2025-01-01T00:00:00") for r in old])
    cutoff = "2026-01-01T00:00:00"
    hits = vec.search_scored(FakeModel().encode(SHARED_CHUNK).tolist(), limit=40,
                             where_clause=f"timestamp >= '{cutoff}'")
    assert len({h["chunk"].chunk_hash for h in hits}) == 40
    assert all(h["timestamp"] >= cutoff for h in hits)


def test_distinct_search_stops_when_the_store_runs_out(env):
    # A guard for the widening loop (it must end when the store has no more ids). It
    # passes on the code before T-102 too, which has no loop.
    db, vec, tmp = env
    for i in range(3):
        _ingest(db, vec, _write(tmp / f"tiny{i}.md", SHARED_CHUNK + f" tail {i}"))
    ranked = _cited(limit=10)
    # 1 shared chunk + 3 tails: fewer than asked for, each once, and no endless loop.
    assert len(ranked) == len({r.chunk_hash for r in ranked}) == 4


# -- related readers -------------------------------------------------------------------------
def test_entity_edge_on_a_shared_chunk_returns_one_row_with_its_own_document(env):
    db, vec, tmp, a, b, ida, idb = _ab(env)
    cid = hashlib.sha256(f"{SIZE}:{OVERLAP}:{SHARED_CHUNK}".encode()).hexdigest()
    ent = db.add_entity("Lighthouse", "PLACE")
    db.add_entity_edge(ent, cid, ida, "context")
    edges = db.get_entity_edges("Lighthouse")
    assert len(edges) == 1 and edges[0]["doc_id"] == ida


def test_source_summary_counts_each_documents_own_chunks(env):
    db, vec, tmp, a, b, ida, idb = _ab(env)
    total = sum(r["chunk_count"] for r in db.get_source_summary())
    assert total == sum(len(c) for c in _vector_rows(vec).values())
