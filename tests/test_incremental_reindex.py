"""T-110: an edit re-indexes only the changed part of a file.

Real SQLite and LanceDB in tmp_path, a deterministic hash embedder that records what it is
asked to embed, no model. Chunk boundaries and forced ingests are not changed by T-110.
"""
import hashlib
import threading
from unittest.mock import patch

import numpy as np
import pytest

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


# -- edits ---------------------------------------------------------------------------
def test_editing_one_paragraph_embeds_only_the_affected_chunks(store):
    paragraphs = _paragraphs("harbour", 80)
    path = store.write("log.md", _text(paragraphs))
    first = store.ingest(path)
    before = store.vectors(first.doc_id)
    assert first.reused_chunks == 0
    assert first.re_embedded_chunks == first.n_chunks > 20

    # Same length, so the chunk windows after it stay where they are.
    paragraphs[40] = "A storm closed the harbour." + paragraphs[40][27:]
    store.write("log.md", _text(paragraphs))
    embedder = CountingEmbedder()
    second = store.ingest(path, embedder)

    kept = {c.chunk_hash for c in first.chunks} & {c.chunk_hash for c in second.chunks}
    changed = [c.text for c in second.chunks if c.chunk_hash not in kept]
    assert embedder.texts == changed and 1 <= len(changed) <= 3
    assert any("A storm closed" in t for t in embedder.texts)

    after = store.vectors(second.doc_id)
    assert {i: after[i] for i in kept} == {i: before[i] for i in kept}
    assert store.chunks() == {path: {c.chunk_hash for c in second.chunks}}
    assert second.status == "updated"
    assert second.re_embedded_chunks == len(changed)
    assert second.reused_chunks == second.n_chunks - len(changed)
    assert second.removed_chunks == first.n_chunks  # the whole prior version is replaced


def test_inserted_text_embeds_from_the_edit_onwards(store):
    paragraphs = _paragraphs("insert", 80)
    path = store.write("i.md", _text(paragraphs))
    store.ingest(path)
    at = _text(paragraphs).index(paragraphs[40])
    paragraphs.insert(40, "A new paragraph.")
    store.write("i.md", _text(paragraphs))
    result = store.ingest(path)
    assert result.reused_chunks == sum(c.end_char <= at for c in result.chunks) > 10
    assert result.reused_chunks + result.re_embedded_chunks == result.n_chunks
    store.chunks()


def test_batch_edit_reuses_vectors_that_are_still_buffered(store):
    paragraphs = _paragraphs("buffer", 40)
    path = store.write("b.md", _text(paragraphs))
    v1 = store.load(path)
    paragraphs[35] += "One more line."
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


@pytest.mark.parametrize("forced", [False, True])
def test_vectors_of_another_model_are_not_reused(store, monkeypatch, forced):
    from upii.core.config import config
    paragraphs = _paragraphs("model", 40)
    path = store.write("m.md", _text(paragraphs))
    monkeypatch.setattr(config, "embedding_model", "model-a")
    store.ingest(path, Marked(3.0))
    monkeypatch.setattr(config, "embedding_model", "model-b")
    if forced:  # stores model-b's vectors and leaves the stamp, so the next edit embeds all
        store.ingest(path, Marked(4.0), force=True)
    result = store.ingest(_edited(store, "m.md", paragraphs), Marked(4.0))
    assert result.reused_chunks == 0
    assert {v[0] for v in store.vectors(result.doc_id).values()} <= {4.0, 0.0}
    paragraphs[35] += "One more line."
    store.write("m.md", _text(paragraphs))
    assert store.ingest(path, Marked(4.0)).reused_chunks > 0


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


def test_a_stamp_belongs_to_one_document_one_model_and_its_vectors():
    rows = [("c1", [0.1, 0.2]), ("c2", [0.3, 0.4])]
    stamp = _index_stamp("m1", "d1", rows)
    assert _index_stamp("m1", "d1", rows[::-1]) == stamp  # row order does not matter
    assert stamp not in [_index_stamp("m2", "d1", rows), _index_stamp("m1", "d2", rows),
                         _index_stamp("m1", "d1", rows[:1]),
                         _index_stamp("m1", "d1", rows + rows[:1]),
                         _index_stamp("m1", "d1", [("c1", [0.1, 0.2]), ("c2", [0.3, 0.5])])]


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
    _edited(store, "s.md", paragraphs)
    with pytest.raises(ValueError):
        store.ingest(path, Short())
    assert store.chunks() == {}
    result = store.ingest(path)
    assert store.chunks() == {path: {c.chunk_hash for c in result.chunks}}


def test_failed_embedding_leaves_nothing_half_stored(store):
    class Broken:
        def embed(self, texts, batch_size=32):
            raise RuntimeError("no model")

    path = store.write("k.md", _text(_paragraphs("keep", 20)))
    store.ingest(path)
    store.write("k.md", _text(_paragraphs("other", 20)))
    with pytest.raises(RuntimeError):
        store.ingest(path, Broken())
    assert store.chunks() == {}
    result = store.ingest(path)  # a retry is not skipped
    assert store.chunks() == {path: {c.chunk_hash for c in result.chunks}}


def test_an_edit_keeps_a_version_another_writer_stored_meanwhile(store):
    """The prior version goes before embedding starts, never one stored during it."""
    paragraphs = _paragraphs("race", 40)
    path = store.write("r.md", _text(paragraphs))
    store.ingest(path)
    slow = store.load(_edited(store, "r.md", paragraphs))
    newest = store.write("r.md", _text(paragraphs + ["The newest line."]))

    class Overtaken(CountingEmbedder):
        def embed(self, texts, batch_size=32):
            self.other = store.ingest(newest)
            return super().embed(texts)

    embedder, upsert = Overtaken(), store.db.upsert_document

    def refuse_slow(doc, *args, **kw):
        if doc is slow:
            raise RuntimeError("write failed")
        return upsert(doc, *args, **kw)

    with patch.object(store.db, "upsert_document", refuse_slow), pytest.raises(RuntimeError):
        ingest_document(slow, store.db, store.vec, embedder, RecursiveChunker())
    assert store.chunks() == {path: {c.chunk_hash for c in embedder.other.chunks}}


def test_an_edit_never_removes_a_version_stored_after_it_looked(store, monkeypatch):
    """Another writer stores a newer version while a batch writes out its buffer."""
    paragraphs = _paragraphs("late", 40)
    path = store.write("r.md", _text(paragraphs))
    store.ingest(path)
    slow = store.load(_edited(store, "r.md", paragraphs))
    other = store.load(store.write("z.md", "other"))
    newest = store.write("r.md", _text(paragraphs + ["The newest line."]))
    add, seen = store.vec.add, []

    def add_then_overtaken(chunks):
        add(chunks)
        if not seen:
            seen.append(None)
            seen.append(store.ingest(newest))

    upsert = store.db.upsert_document

    def refuse_slow(doc, *args, **kw):
        if doc is slow:
            raise RuntimeError("write failed")
        return upsert(doc, *args, **kw)

    monkeypatch.setattr(store.vec, "add", add_then_overtaken)
    monkeypatch.setattr(store.db, "upsert_document", refuse_slow)
    with pytest.raises(RuntimeError):
        ingest_documents([other, slow], store.db, store.vec, CountingEmbedder(),
                         RecursiveChunker())
    assert store.chunks()[path] == {c.chunk_hash for c in seen[1].chunks}


@pytest.mark.parametrize("fails", [True, False])
def test_an_edit_never_removes_a_version_stored_while_the_model_loads(store, monkeypatch, fails):
    from upii.analysis import embeddings
    paragraphs = _paragraphs("cold", 40)
    path = store.write("c.md", _text(paragraphs))
    store.ingest(path)
    slow = store.load(_edited(store, "c.md", paragraphs))
    newest = store.write("c.md", _text(paragraphs + ["The newest line."]))
    seen = []

    class Loading:
        def __init__(self, name):
            seen.append(store.ingest(newest))

        def encode(self, texts, **kw):
            if fails:
                raise RuntimeError("model failed")
            return np.array(CountingEmbedder().embed(texts))

    monkeypatch.setattr(embeddings, "SentenceTransformer", Loading)
    monkeypatch.setattr(embeddings.Embedder, "_instance", None)
    monkeypatch.setattr(embeddings.Embedder, "_named", (None, None))
    if fails:
        with pytest.raises(RuntimeError):
            ingest_document(slow, store.db, store.vec, embeddings.Embedder(), RecursiveChunker())
    else:
        ingest_document(slow, store.db, store.vec, embeddings.Embedder(), RecursiveChunker())
    assert {c.chunk_hash for c in seen[0].chunks} <= store.chunks()[path]


def test_one_ingest_keeps_one_loaded_model(store, monkeypatch):
    """The model is replaced, and the setting changed, while a document is embedded."""
    from upii.analysis.embeddings import Embedder
    from upii.core.config import config

    class Loaded:
        def __init__(self, mark, then=None):
            self.mark, self.then = mark, then

        def encode(self, texts, **kw):
            if self.then:
                self.then()
            return np.array(Marked(self.mark).embed(texts))

    def swap():
        config.embedding_model = "model-a"
        Embedder._instance = Loaded(3.0)

    monkeypatch.setattr(Embedder, "_named", (None, None))
    monkeypatch.setattr(config, "embedding_model", "model-b")
    monkeypatch.setattr(Embedder, "_instance", Loaded(4.0, swap))
    paragraphs = _paragraphs("bound", 40)
    path = store.write("l.md", _text(paragraphs))
    first = store.ingest(path, Embedder())  # made by model-b, and stamped so
    rows = store.vec.embeddings_for_doc(first.doc_id)
    assert store.db.get_index_stamp(first.doc_id) == _index_stamp("model-b", first.doc_id, rows)
    paragraphs[35] += "One more line."
    store.write("l.md", _text(paragraphs))
    result = store.ingest(path, Embedder())
    assert result.reused_chunks == 0
    assert {v[0] for v in store.vectors(result.doc_id).values()} <= {3.0, 0.0}


def test_concurrent_first_uses_load_one_model(monkeypatch):
    from upii.analysis import embeddings
    loads, inside = [], threading.Event()

    def load(name):
        loads.append(name)
        inside.wait(0.2)  # time for the second thread to get here, if it could
        return object()

    monkeypatch.setattr(embeddings, "SentenceTransformer", load)
    monkeypatch.setattr(embeddings.Embedder, "_instance", None)
    monkeypatch.setattr(embeddings.Embedder, "_named", (None, None))
    threads = [threading.Thread(target=embeddings.Embedder.get_instance) for _ in range(2)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(loads) == 1


def test_a_setting_changed_while_embedding_never_mixes_models(store, monkeypatch):
    from upii.core.config import config

    class Switching(Marked):
        def embed(self, texts, batch_size=32):
            vectors = super().embed(texts)
            config.embedding_model = "model-b"
            return vectors

    monkeypatch.setattr(config, "embedding_model", "model-a")
    paragraphs = _paragraphs("switch", 40)
    path = store.write("s.md", _text(paragraphs))
    store.ingest(path, Marked(3.0))
    paragraphs[35] += "One more line."
    store.write("s.md", _text(paragraphs))
    result = store.ingest(path, Switching(3.0))
    assert result.reused_chunks == 0
    assert store.db.get_index_stamp(result.doc_id) is None
    paragraphs[35] += "Another line."
    store.write("s.md", _text(paragraphs))
    result = store.ingest(path, Marked(4.0))
    assert {v[0] for v in store.vectors(result.doc_id).values()} <= {4.0, 0.0}


def test_a_model_still_loaded_after_the_setting_changed_is_named(store, monkeypatch):
    from upii.analysis.embeddings import Embedder
    from upii.core.config import config

    class Loaded:
        def __init__(self, mark):
            self.mark = mark

        def encode(self, texts, **kw):
            return np.array(Marked(self.mark).embed(texts))

    monkeypatch.setattr(Embedder, "_named", (None, None))
    monkeypatch.setattr(config, "embedding_model", "model-a")
    monkeypatch.setattr(Embedder, "_instance", Loaded(3.0))
    paragraphs = _paragraphs("loaded", 40)
    path = store.write("l.md", _text(paragraphs))
    store.ingest(path, Embedder())
    monkeypatch.setattr(config, "embedding_model", "model-b")
    paragraphs[35] += "One more line."
    store.write("l.md", _text(paragraphs))
    assert store.ingest(path, Embedder()).reused_chunks > 0  # still model-a on both sides
    monkeypatch.setattr(Embedder, "_instance", Loaded(4.0))
    paragraphs[35] += "Another line."
    store.write("l.md", _text(paragraphs))
    result = store.ingest(path, Embedder())
    assert {v[0] for v in store.vectors(result.doc_id).values()} <= {4.0, 0.0}


def test_an_interrupted_edit_is_not_taken_for_unchanged(store, monkeypatch):
    class Killed(BaseException):
        pass

    paragraphs = _paragraphs("stop", 40)
    original = _text(paragraphs)
    path = store.write("i.md", original)
    store.ingest(path)
    before = store.chunks()
    _edited(store, "i.md", paragraphs)
    delete = store.vec.delete

    def stop(doc_id):
        delete(doc_id)
        raise Killed

    with monkeypatch.context() as m, pytest.raises(Killed):
        m.setattr(store.vec, "delete", stop)
        store.ingest(path)
    store.write("i.md", original)
    assert store.ingest(path).status == "ingested"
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
