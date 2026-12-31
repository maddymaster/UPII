"""T-110: an edit re-indexes only the changed part of a file.

Real SQLite and LanceDB in tmp_path, a deterministic hash embedder that records what it is
asked to embed, no model.
"""
import hashlib
import random
import sqlite3
from datetime import datetime
from unittest.mock import patch

import pytest

from upii.core.errors import StorageError
from upii.core.types import Chunk, Document, Task
from upii.ingestion.chunker import RecursiveChunker
from upii.ingestion.loader import LocalLoader
from upii.ingestion.pipeline import (_index_stamp, ingest_document, ingest_documents,
                                     remove_document)
from upii.storage.db import DB
from upii.storage.vector import LocalVectorStore


class CountingEmbedder:
    def __init__(self):
        self.texts = []

    def embed(self, texts, batch_size=32):
        self.texts.extend(texts)
        return [[b / 255.0 for b in hashlib.sha256(t.encode("utf-8")).digest()[:8]]
                for t in texts]


class Store:
    def __init__(self, tmp):
        self.tmp, self.db, self.vec = tmp, DB(), LocalVectorStore()
        self.db.init_db()

    def write(self, name, text):
        path = self.tmp / name
        path.write_text(text, encoding="utf-8")
        return str(path)

    def load(self, path):
        return next(iter(LocalLoader().load(path)))

    def ingest(self, path, embedder=None, **kw):
        return ingest_document(self.load(path), self.db, self.vec,
                               embedder or CountingEmbedder(), RecursiveChunker(), **kw)

    def chunks(self):
        """{path: set(chunk_id)} from SQLite, after checking LanceDB holds the same rows."""
        conn = self.db.get_connection()
        try:
            rows = conn.execute("SELECT doc_id, chunk_id FROM chunks").fetchall()
            paths = dict(conn.execute("SELECT doc_id, source_path FROM documents").fetchall())
        finally:
            conn.close()
        assert sorted(rows) == sorted((r["doc_id"], r["id"]) for r in self.vec.chunk_rows())
        out = {p: set() for p in paths.values()}
        for doc_id, chunk_id in rows:
            out[paths[doc_id]].add(chunk_id)
        return out

    def edges(self):
        conn = self.db.get_connection()
        try:
            return sorted(conn.execute("SELECT edge_id, chunk_hash, source_doc_id FROM entity_edges"))
        finally:
            conn.close()

    def vectors(self, doc_id):
        return dict(self.vec.embeddings_for_doc(doc_id))


@pytest.fixture
def store(tmp_path):
    with patch("upii.core.config.config.db_path", str(tmp_path / "upii.db")), \
         patch("upii.core.config.config.vector_store_path", str(tmp_path / "vectors")):
        yield Store(tmp_path)


def _paragraphs(tag, n):
    return [f"{tag} paragraph {i} opens here. " + f"The {tag} log {i} notes tide and wind. " * 6
            for i in range(n)]


def _text(paragraphs):
    return "\n\n".join(paragraphs) + "\n"


def _ids(text):
    doc = Document(path="x", content=text, content_hash="x", created_at=datetime(2026, 1, 1),
                   doc_id="x")
    return [c.chunk_hash for c in RecursiveChunker().chunk(doc)]


# -- edits ---------------------------------------------------------------------------
def test_editing_one_paragraph_embeds_only_the_affected_chunks(store):
    paragraphs = _paragraphs("harbour", 80)
    path = store.write("log.md", _text(paragraphs))
    first = store.ingest(path)
    before = store.vectors(first.doc_id)
    assert first.reused_chunks == 0
    assert first.re_embedded_chunks == first.n_chunks > 20

    paragraphs[40] = "A storm closed the harbour. " + paragraphs[40]
    store.write("log.md", _text(paragraphs))
    embedder = CountingEmbedder()
    second = store.ingest(path, embedder)

    kept = {c.chunk_hash for c in first.chunks} & {c.chunk_hash for c in second.chunks}
    changed = [c.text for c in second.chunks if c.chunk_hash not in kept]
    assert embedder.texts == changed and 1 <= len(changed) <= 8
    assert any("A storm closed" in t for t in embedder.texts)

    after = store.vectors(second.doc_id)
    assert {i: after[i] for i in kept} == {i: before[i] for i in kept}
    assert store.chunks() == {path: {c.chunk_hash for c in second.chunks}}
    assert second.status == "updated"
    assert second.re_embedded_chunks == len(changed)
    assert second.reused_chunks == second.n_chunks - len(changed)
    assert second.removed_chunks == first.n_chunks - len(kept)


def test_batch_edit_reuses_vectors_that_are_still_buffered(store):
    paragraphs = _paragraphs("buffer", 40)
    path = store.write("b.md", _text(paragraphs))
    v1 = store.load(path)
    paragraphs[20] += "One more line."
    store.write("b.md", _text(paragraphs))
    v2 = store.load(path)
    first, second = ingest_documents([v1, v2], store.db, store.vec, CountingEmbedder(),
                                     RecursiveChunker(), batch_chunks=10_000)
    assert second.reused_chunks > second.re_embedded_chunks > 0
    assert store.chunks() == {path: {c.chunk_hash for c in second.chunks}}


def test_force_embeds_everything_again(store):
    path = store.write("f.md", _text(_paragraphs("force", 30)))
    store.ingest(path)
    again = store.ingest(path, force=True)
    assert again.reused_chunks == 0 and again.re_embedded_chunks == again.n_chunks
    store.write("f.md", _text(_paragraphs("force", 31)))
    edited = store.ingest(path, force=True)
    assert edited.reused_chunks == 0 and edited.re_embedded_chunks == edited.n_chunks
    store.chunks()


class Marked(CountingEmbedder):
    """Vectors that name their model, except short texts, which every model embeds alike."""
    def __init__(self, mark):
        super().__init__()
        self.mark = mark

    def embed(self, texts, batch_size=32):
        super().embed(texts)
        return [[self.mark if len(t) >= 500 else 0.0, 1.0] for t in texts]


def _edited(store, name, paragraphs):
    paragraphs[5] += "One more line."
    return store.write(name, _text(paragraphs))


@pytest.mark.parametrize("first_forced", [False, True])
def test_vectors_of_another_model_are_not_reused(store, monkeypatch, first_forced):
    from upii.core.config import config
    paragraphs = _paragraphs("model", 40)
    path = store.write("m.md", _text(paragraphs))
    monkeypatch.setattr(config, "embedding_model", "model-a")
    store.ingest(path, Marked(3.0))
    monkeypatch.setattr(config, "embedding_model", "model-b")
    if first_forced:  # the stored version now belongs to model-b
        store.ingest(path, Marked(4.0), force=True)
    result = store.ingest(_edited(store, "m.md", paragraphs), Marked(4.0))
    assert (result.reused_chunks > 0) == first_forced
    assert {v[0] for v in store.vectors(result.doc_id).values()} <= {4.0, 0.0}


def test_stored_version_without_a_valid_stamp_is_not_reused(store):
    """Written by an earlier release, or with a stamp the file brought itself."""
    paragraphs = _paragraphs("old", 40)
    path = store.write("o.md", "---\nindex_stamp: abc\nscore: .nan\n---\n" + _text(paragraphs))
    doc_id = store.ingest(path).doc_id
    assert store.db.get_index_stamp(doc_id) not in (None, "abc")
    store.ingest(path, force=True)
    assert store.db.get_index_stamp(doc_id) not in (None, "abc")
    for metadata in ('{"index_stamp": "abc"}', '["index_stamp"]', "{", None):
        conn = store.db.get_connection()
        conn.execute("UPDATE documents SET metadata = ?", (metadata,))
        conn.commit()
        conn.close()
        assert store.ingest(_edited(store, "o.md", paragraphs)).reused_chunks == 0
    assert store.ingest(_edited(store, "o.md", paragraphs)).reused_chunks > 0


def test_vectors_replaced_by_another_writer_are_not_reused(store):
    """An older release re-embeds a file with another model and leaves the stamp alone."""
    paragraphs = _paragraphs("swap", 40)
    path = store.write("w.md", _text(paragraphs))
    first = store.ingest(path, Marked(3.0))
    stamp = store.db.get_index_stamp(first.doc_id)
    for chunk in first.chunks:
        chunk.embedding = [4.0, 1.0]
    store.vec.delete(first.doc_id)
    store.vec.add(first.chunks)
    assert store.db.get_index_stamp(first.doc_id) == stamp
    result = store.ingest(_edited(store, "w.md", paragraphs), Marked(3.0))
    assert result.reused_chunks == 0
    assert {v[0] for v in store.vectors(result.doc_id).values()} <= {3.0, 0.0}


def test_a_stamp_belongs_to_one_document_one_model_and_its_vectors(monkeypatch):
    from upii.core.config import config
    rows = [("c1", [0.1, 0.2]), ("c2", [0.3, 0.4])]
    stamp = _index_stamp("d1", rows)
    assert _index_stamp("d1", rows[::-1]) == stamp  # row order does not matter
    others = [_index_stamp("d2", rows), _index_stamp("d1", rows[:1]),
              _index_stamp("d1", rows + rows[:1]),
              _index_stamp("d1", [("c1", [0.1, 0.2]), ("c2", [0.3, 0.5])])]
    monkeypatch.setattr(config, "embedding_model", "another-model")
    assert stamp not in others + [_index_stamp("d1", rows)]


@pytest.mark.parametrize("step", ["db.upsert_document", "db.add_chunks",
                                  "db.write_entities_for_doc", "vec.delete"])
@pytest.mark.parametrize("chunker", [RecursiveChunker(), RecursiveChunker(500, 100)])
def test_failed_force_changes_nothing(store, monkeypatch, step, chunker):
    """Also when the forced ingest would cut the file into other chunks."""
    from upii.core.config import config
    paragraphs = [f"Project Omega {p}" for p in _paragraphs("stop", 40)]
    path = store.write("p.md", _text(paragraphs))
    first = ingest_document(store.load(path), store.db, store.vec, Marked(3.0), chunker)
    before = store.chunks(), store.vectors(first.doc_id), store.edges()
    assert before[2]
    monkeypatch.setattr(config, "embedding_model", "model-b")

    def fail(*args, **kw):
        raise RuntimeError("write failed")

    with monkeypatch.context() as m:
        owner, name = step.split(".")
        m.setattr(getattr(store, owner), name, fail)
        with pytest.raises(RuntimeError):
            store.ingest(path, Marked(4.0), force=True)
    assert (store.chunks(), store.vectors(first.doc_id), store.edges()) == before
    result = store.ingest(_edited(store, "p.md", paragraphs), Marked(4.0))
    assert result.reused_chunks == 0
    assert {v[0] for v in store.vectors(result.doc_id).values()} <= {4.0, 0.0}


def test_force_keeps_tasks_when_the_chunks_change(store):
    from upii.analysis.nlp import TaskExtractor
    paragraphs = _paragraphs("task", 40)
    paragraphs[8] = "TODO: check logs"   # the same words in two places
    paragraphs[30] = "TODO: check logs"
    path = store.write("t.md", _text(paragraphs))
    first = ingest_document(store.load(path), store.db, store.vec, CountingEmbedder(),
                            RecursiveChunker(700, 0))
    store.db.add_tasks(TaskExtractor().extract(first.chunks))
    old = store.db.get_tasks()
    assert len(old) == 2
    late = next(t for t in old if t.source_chunk_id == max(
        (c for c in first.chunks if "TODO" in c.text), key=lambda c: c.start_char).chunk_hash)
    store.db.update_task_status(late.task_id, "done")

    result = ingest_document(store.load(path), store.db, store.vec, CountingEmbedder(),
                             RecursiveChunker(1000, 0), force=True)
    store.db.add_tasks(TaskExtractor().extract(result.chunks))
    tasks = {t.task_id: t for t in store.db.get_tasks()}
    assert set(tasks) == {t.task_id for t in old}  # none lost, none repeated
    assert tasks[late.task_id].status == "done"
    where = {c.chunk_hash: c for c in result.chunks}
    text = store.load(path).content
    assert where[tasks[late.task_id].source_chunk_id].end_char > text.rindex("TODO")
    for t in tasks.values():
        assert t.description in where[t.source_chunk_id].text
    conn = store.db.get_connection()
    try:
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        conn.close()


def test_task_moves_to_the_chunk_that_holds_it_not_the_largest_overlap(store):
    text = "x" * 640 + "\nTODO: check logs\n" + "y" * 600

    def cut(*ends):
        starts = (0,) + ends[:-1]
        return [Chunk(doc_hash="d", chunk_hash=f"{a}-{b}", text=text[a:b], start_char=a,
                      end_char=b, index=i) for i, (a, b) in enumerate(zip(starts, ends))]

    doc = Document(path="d.md", content=text, content_hash="h", created_at=None, doc_id="d")
    store.db.upsert_document(doc, "d")
    store.db.add_chunks(cut(700, len(text)))
    store.db.add_tasks([Task(task_id="t", description="check logs", source_chunk_id="0-700",
                             source_doc_id="d")])
    store.db.add_chunks(cut(600, len(text)), replace_doc_id="d")
    assert store.db.get_tasks()[0].source_chunk_id == f"600-{len(text)}"


def _state(store, *doc_ids):
    return store.chunks(), [store.vectors(d) for d in doc_ids], store.edges()


@pytest.mark.parametrize("edit", [False, True])
def test_an_open_reader_stops_the_ingest_with_nothing_lost(store, monkeypatch, edit):
    monkeypatch.setattr(DB, "get_connection", lambda self: sqlite3.connect(self.path, timeout=0.1))
    paragraphs = _paragraphs("read", 40)
    path = store.write("r.md", _text(paragraphs))
    first = ingest_document(store.load(path), store.db, store.vec, Marked(3.0),
                            RecursiveChunker(700, 100))
    if edit:
        _edited(store, "r.md", paragraphs)
    before = _state(store, first.doc_id)
    reader = store.db.get_connection()
    try:
        reader.execute("BEGIN")
        reader.execute("SELECT * FROM chunks").fetchall()
        with pytest.raises(StorageError, match="in use"):
            store.ingest(path, Marked(4.0), force=not edit)
    finally:
        reader.close()
    assert _state(store, first.doc_id) == before
    result = store.ingest(path, Marked(4.0), force=not edit)
    assert result.status == ("updated" if edit else "ingested")
    assert len(store.vectors(result.doc_id)) == result.n_chunks
    store.chunks()


@pytest.mark.parametrize("edit", [False, True])
def test_a_commit_that_fails_brings_the_vectors_back(store, monkeypatch, edit):
    class NoCommit(sqlite3.Connection):
        def commit(self):
            raise sqlite3.OperationalError("disk is full")

    paragraphs = _paragraphs("full", 40)
    path = store.write("d.md", _text(paragraphs))
    first = store.ingest(path)
    rows = store.vec.rows_for_doc(first.doc_id).to_pylist()
    before = _state(store, first.doc_id)
    if edit:
        _edited(store, "d.md", paragraphs)
    with monkeypatch.context() as m:
        m.setattr(DB, "get_connection", lambda self: sqlite3.connect(self.path, factory=NoCommit))
        with pytest.raises(sqlite3.OperationalError):
            store.ingest(path, force=not edit)
    assert _state(store, first.doc_id) == before
    key = lambda row: row["id"]  # noqa: E731
    assert sorted(store.vec.rows_for_doc(first.doc_id).to_pylist(), key=key) == sorted(rows, key=key)
    if edit:
        assert store.ingest(path).reused_chunks > 0


@pytest.mark.parametrize("first_chunker", [RecursiveChunker(), RecursiveChunker(700, 100)])
def test_every_task_line_is_listed_once(store, first_chunker):
    from upii.analysis.nlp import TaskExtractor

    def ingest(chunker, **kw):
        r = ingest_document(store.load(path), store.db, store.vec, CountingEmbedder(), chunker, **kw)
        store.db.add_tasks(TaskExtractor().extract(r.chunks))
        return r

    # A task on every fourth line, all with the same words, so many fall into overlaps.
    lines = ["TODO: check logs" if i % 4 == 0 else f"journal {i} " + "abcde " * (i % 30)
             for i in range(160)]
    path = store.write("n.md", "\n\n".join(lines) + "\n")
    ingest(first_chunker)
    ids = {t.task_id for t in store.db.get_tasks()}
    assert len(ids) == 40
    for task_id in sorted(ids)[:15]:
        store.db.update_task_status(task_id, "done")
    done = {t.task_id for t in store.db.get_tasks(status="done")}
    for chunker in (RecursiveChunker(), RecursiveChunker(), RecursiveChunker(500, 200)):
        ingest(chunker, force=True)
        assert {t.task_id for t in store.db.get_tasks()} == ids
        assert {t.task_id for t in store.db.get_tasks(status="done")} == done


def test_a_task_cut_off_by_a_chunk_end_is_not_listed_twice():
    from upii.analysis.nlp import TaskExtractor
    text = "intro\n- [ ] water the plants on the balcony\nmore"
    chunks = [Chunk(doc_hash="d", chunk_hash=str(i), text=text[a:b], start_char=a, end_char=b)
              for i, (a, b) in enumerate([(0, 24), (4, len(text)), (6, 45)])]
    assert [t.description for t in TaskExtractor().extract(chunks)] == [
        "water the plants on the balcony"]


@pytest.mark.parametrize("answer", [lambda v: v[:-1], lambda v: v + v[:1],
                                    lambda v: v[:-1] + [None], lambda v: v[:-1] + [[]],
                                    lambda v: []])
def test_incomplete_embeddings_are_refused(store, answer):
    class Short(CountingEmbedder):
        def embed(self, texts, batch_size=32):
            return answer(super().embed(texts))

    paragraphs = _paragraphs("short", 30)
    path = store.write("s.md", _text(paragraphs))
    with pytest.raises(ValueError):
        store.ingest(path, Short())
    assert store.chunks() == {}
    assert store.ingest(path).status == "ingested"  # a retry is not skipped
    before = store.chunks()
    _edited(store, "s.md", paragraphs)
    with pytest.raises(ValueError):
        store.ingest(path, Short())
    assert store.chunks() == before
    assert store.ingest(path).status == "updated"


def test_force_drops_rows_from_an_earlier_chunking(store):
    path = store.write("c.md", _text(_paragraphs("rows", 30)))
    doc = store.load(path)
    ingest_document(doc, store.db, store.vec, CountingEmbedder(), RecursiveChunker(700, 100))
    result = store.ingest(path, force=True)
    assert store.chunks() == {path: {c.chunk_hash for c in result.chunks}}


def test_failed_embedding_keeps_the_stored_version(store):
    class Broken:
        def embed(self, texts, batch_size=32):
            raise RuntimeError("no model")

    path = store.write("k.md", _text(_paragraphs("keep", 20)))
    store.ingest(path)
    before = store.chunks()
    store.write("k.md", _text(_paragraphs("other", 20)))
    with pytest.raises(RuntimeError):
        store.ingest(path, Broken())
    assert store.chunks() == before


# -- files that share content ----------------------------------------------------------
@pytest.mark.parametrize("edited", ["a.md", "b.md"])
def test_edit_keeps_chunks_another_file_still_uses(store, edited):
    shared = _paragraphs("shared", 40)
    a = store.write("a.md", _text(shared + _paragraphs("only-a", 10)))
    b = store.write("b.md", _text(shared + _paragraphs("only-b", 10)))
    ra, rb = store.ingest(a), store.ingest(b)
    common = {c.chunk_hash for c in ra.chunks} & {c.chunk_hash for c in rb.chunks}
    assert len(common) > 5

    path, other = (a, b) if edited == "a.md" else (b, a)
    other_doc = rb if other == b else ra
    vectors = store.vectors(other_doc.doc_id)
    chunks = store.chunks()[other]
    store.write(edited, _text(_paragraphs("rewritten", 40)))
    result = store.ingest(path)

    now = store.chunks()
    assert now[other] == chunks and common <= now[other]
    assert store.vectors(other_doc.doc_id) == vectors
    assert not common & now[path]
    assert result.removed_chunks > 0

    remove_document(store.db, store.vec, path=path)
    assert store.chunks() == {other: chunks}


# -- chunk boundaries ------------------------------------------------------------------
def test_edits_move_only_nearby_chunks():
    paragraphs = _paragraphs("stable", 200)
    base = _ids(_text(paragraphs))
    rng = random.Random(110)
    lost = []
    for _ in range(40):
        at, edited = rng.randrange(len(paragraphs)), list(paragraphs)
        kind = rng.choice(["insert", "remove", "change"])
        if kind == "insert":
            edited.insert(at, "An inserted note about the pier.")
        elif kind == "remove":
            del edited[at]
        else:
            edited[at] = "Changed. " + edited[at]
        lost.append(len(set(base) - set(_ids(_text(edited)))))
    assert max(lost) <= 15 and sum(lost) / len(lost) <= 7, (len(base), lost)


@pytest.mark.parametrize("text", [
    "",
    "word " * 1200,                          # one long line
    "\n".join(f"line {i}" for i in range(900)),
    "same line\n" * 600,                     # nothing to tell lines apart
    "\n\n" * 1500,
    "# Title\n\n" + "body text. " * 400 + "\n# Next\n" + "more text. " * 400,
])
def test_chunks_cover_the_whole_text(text):
    doc = Document(path="x", content=text, content_hash="x", created_at=None, doc_id="x")
    chunks = RecursiveChunker().chunk(doc)
    assert [c.index for c in chunks] == list(range(len(chunks)))
    covered = 0
    for c in chunks:
        assert c.text == text[c.start_char:c.end_char] and 0 < len(c.text) <= 1000
        assert c.start_char <= covered
        covered = max(covered, c.end_char)
    assert covered == len(text)


def test_text_around_a_section_start_stays_together():
    filler = "Coastal reports mention rain and wind. " * 30
    for i in range(10):
        text = (filler[:1030 + 10 * i] + f" The launch password for vessel {i} is\nORCHID{i} "
                "and expires on Sunday. " + "The forecast remains cloudy. " * 41)
        doc = Document(path="x", content=text, content_hash="x", created_at=None, doc_id="x")
        assert any(f"vessel {i} is\nORCHID{i} and expires" in c.text
                   for c in RecursiveChunker().chunk(doc))


@pytest.mark.parametrize("size, overlap", [(10, 10), (10, 11), (10, -1), (0, 0)])
def test_impossible_overlap_is_refused(size, overlap):
    with pytest.raises(ValueError):
        RecursiveChunker(size, overlap)


def test_short_or_unbroken_text_is_chunked_as_before():
    for text in ("\n".join(f"note {i}" for i in range(230))[:1999], "word " * 1200):
        doc = Document(path="x", content=text, content_hash="x", created_at=None, doc_id="x")
        assert [(c.start_char, c.end_char) for c in RecursiveChunker().chunk(doc)] == \
            [(s, min(s + 1000, len(text))) for s in range(0, len(text), 800)]
