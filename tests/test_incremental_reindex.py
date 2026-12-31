"""T-110: an edit re-indexes only the changed part of a file.

Real SQLite and LanceDB in tmp_path, a deterministic hash embedder that records what it is
asked to embed, no model.
"""
import hashlib
import random
from datetime import datetime
from unittest.mock import patch

import pytest

from upii.core.types import Document
from upii.ingestion.chunker import RecursiveChunker
from upii.ingestion.loader import LocalLoader
from upii.ingestion.pipeline import ingest_document, ingest_documents, remove_document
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

    def vectors(self, doc_id):
        return self.vec.embeddings_for_doc(doc_id)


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
    # The changed chunks, then one unchanged chunk that checks the model is the same.
    changed = [c.text for c in second.chunks if c.chunk_hash not in kept]
    assert embedder.texts[:-1] == changed and 1 <= len(changed) <= 8
    assert embedder.texts[-1] in {c.text for c in first.chunks if c.chunk_hash in kept}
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


def test_changed_embedding_model_is_not_mixed_with_the_old_one(store):
    class OtherModel(CountingEmbedder):
        def embed(self, texts, batch_size=32):
            return [[1.0 - x for x in v] for v in super().embed(texts)]

    paragraphs = _paragraphs("model", 40)
    path = store.write("m.md", _text(paragraphs))
    store.ingest(path)
    paragraphs[5] += "One more line."
    store.write("m.md", _text(paragraphs))
    result = store.ingest(path, OtherModel())
    assert result.reused_chunks == 0 and result.re_embedded_chunks == result.n_chunks
    expected = dict(zip([c.chunk_hash for c in result.chunks],
                        OtherModel().embed([c.text for c in result.chunks])))
    for chunk_id, vector in store.vectors(result.doc_id).items():
        assert vector == pytest.approx(expected[chunk_id], abs=1e-6)


def test_model_check_tolerates_rounding_noise(store):
    class Noisy(CountingEmbedder):
        def embed(self, texts, batch_size=32):
            return [[x + 1e-5 for x in v] for v in super().embed(texts)]

    paragraphs = _paragraphs("noise", 40)
    path = store.write("n.md", _text(paragraphs))
    store.ingest(path)
    paragraphs[5] += "One more line."
    store.write("n.md", _text(paragraphs))
    assert store.ingest(path, Noisy()).reused_chunks > 0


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
