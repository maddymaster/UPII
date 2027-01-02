"""Single, deterministic ingest/remove code path.

Every place that promotes content into long-term memory (the `ingest` command, the
`watch`-approve flow, the demo seed) goes through here, so the dedup / edit / delete
semantics are defined once:

- **dedup**   — re-ingesting unchanged bytes is a no-op (same ``content_hash`` present).
- **edit**    — a changed file keeps its path but gets a new ``content_hash``. Chunks whose
                text is unchanged keep their id and stored vector; only new or changed
                chunks are embedded. The prior version (chunks + vectors + metadata) is
                removed before the new one is written.
- **delete**  — removing a file purges its chunks, vectors and metadata.

Identity is content-addressed throughout: ``doc_id = doc_id_for(content_hash)`` and the
chunk id is a pure function of (chunk text, chunker config). Storage is therefore a pure
function of the corpus + config — re-ingesting converges to an identical state.
"""

import hashlib
from array import array
from dataclasses import dataclass
from typing import List, Optional

from upii.core.config import config
from upii.core.types import Document, Chunk
from upii.ingestion.identity import doc_id_for
from upii.core.timeutil import document_datetime_to_naive_utc
from upii.analysis.entity_extractor import EntityExtractor

# One shared extractor: its regexes compile once, and it is stateless per call.
_ENTITY_EXTRACTOR = EntityExtractor()


@dataclass
class IngestResult:
    status: str          # "skipped" (unchanged) | "ingested" (new) | "updated" (edit)
    doc_id: str
    content_hash: str
    n_chunks: int = 0    # chunks written for this document
    removed_chunks: int = 0  # stale chunks purged (prior version of an edited file)
    chunks: Optional[List[Chunk]] = None  # populated when (re)stored, else None
    doc_path: Optional[str] = None  # source path, so batch callers can report per-doc
    reused_chunks: int = 0   # unchanged chunks that kept their stored vector
    re_embedded_chunks: int = 0  # new or changed chunks that were embedded


def _prior_versions(doc: Document, db) -> list:
    """Documents stored at ``doc.path`` whose content differs from ``doc``."""
    return [d for d in db.get_documents_by_path(doc.path)
            if d["content_hash"] != doc.content_hash]


def _remove_versions(prior: list, db, vector_store, model=None, flush=None):
    """Remove the documents in ``prior``, the earlier versions of a file being ingested.

    Returns ``(removed, known)``: the number of stale chunks purged, and the vectors that
    can be reused, as ``{chunk id: vector}``. This is the edit path: same source path, new
    content hash. A version's vectors are reusable only if its stamp matches them and
    ``model``; with ``model=None`` none are.

    ``flush`` is called at most once, before any vector is read or anything is deleted: a
    pending write for a document we are about to delete would otherwise land *after* the
    delete and resurrect its vectors.
    """
    if prior and flush is not None:
        flush()
    removed, known = 0, {}
    for old in prior:
        if model is not None:
            rows = vector_store.embeddings_for_doc(old["doc_id"])
            if db.get_index_stamp(old["doc_id"]) == _index_stamp(model, old["doc_id"], rows):
                known.update(rows)
        res = db.delete_document(old["content_hash"])
        if res:
            vector_store.delete(res["doc_id"])
            removed += len(res["chunk_ids"])
    return removed, known


def _model_name(embedder) -> str:
    """The model ``embedder`` uses now, or else the one in the settings."""
    name = getattr(embedder, "model_name", None)
    return name if isinstance(name, str) else str(getattr(config, "embedding_model", ""))


def _index_stamp(model: str, doc_id: str, rows) -> str:
    """Ties a document's stored vectors to the embedding model they were made with.

    ``rows`` are the document's ``(chunk id, vector)`` rows. The stamp covers the vectors
    themselves, so it stops matching when anything else replaces them (an older release,
    for example) or when a write stopped half way. It covers the ``doc_id``, a hash of the
    file's content, so no file can carry a valid stamp for itself in its own frontmatter.
    """
    digest = hashlib.sha256(f"{doc_id}:{model}".encode("utf-8"))
    # The vector store keeps 32-bit floats, so compare at that precision.
    for chunk_id, vector in sorted((i, array("f", v).tobytes()) for i, v in rows):
        digest.update(chunk_id.encode("utf-8") + vector)
    return digest.hexdigest()


def _embed(embedder, texts) -> list:
    """Embed ``texts``, refusing an answer that does not hold one vector per text."""
    if not texts:
        return []
    vectors = embedder.embed(texts)
    if len(vectors) != len(texts) or any(v is None or len(v) == 0 for v in vectors):
        raise ValueError(f"The embedding model did not return a vector for each of {len(texts)} chunks")
    return vectors


def _ingest_core(doc, db, vector_store, embedder, chunker, force, flush=None):
    """Dedup, purge, chunk, embed and write metadata for one document.

    Returns ``(result, chunks_to_index)``. Writing those chunks to the vector store is
    the caller's job, which is what lets a batch caller amortise vector writes while
    keeping the dedup / edit / delete semantics defined exactly once, here.

    ``flush`` (batch callers only) writes out any buffered vectors; it is invoked
    before a prior version is read or anything is deleted, so its vectors can be reused
    and a buffered write can never resurrect deleted rows.
    """
    doc_id = doc_id_for(doc.content_hash)
    doc.doc_id = doc_id

    # 1. Dedup: identical bytes already stored -> no-op.
    if not force and db.get_document_by_hash(doc.content_hash) is not None:
        return IngestResult(status="skipped", doc_id=doc_id, content_hash=doc.content_hash,
                            doc_path=doc.path), []

    # 2. Edit: drop any prior version of this file before writing the new one, and keep its
    #    vectors at hand. An embedding that fails after this leaves the file out of the index
    #    until it is ingested again. ``force`` reuses nothing. The versions are looked up
    #    once, before the model loads or the buffer is written: either can take long, and a
    #    version that another writer stores meanwhile must not be removed.
    prior = _prior_versions(doc, db)
    if hasattr(type(embedder), "bound"):
        embedder = embedder.bound()  # one loaded model for the whole document
    model = _model_name(embedder)
    removed, known = _remove_versions(prior, db, vector_store,
                                      None if force else model, flush)

    # 3. Chunk + embed what the prior version did not hold. A chunk id is a hash of the
    #    chunk's text and the chunker config, so an equal id means an equal vector as long
    #    as the model is the same.
    chunks = chunker.chunk(doc)
    changed = [c for c in chunks if c.chunk_hash not in known]
    vectors = _embed(embedder, [c.text for c in changed])
    same_model = _model_name(embedder) == model
    if not same_model and len(changed) < len(chunks):
        changed = chunks  # the model changed meanwhile: do not mix the two
        vectors = _embed(embedder, [c.text for c in changed])
    for chunk, vector in zip(changed, vectors):
        chunk.embedding = vector
    for chunk in chunks:
        if chunk.embedding is None:
            chunk.embedding = known[chunk.chunk_hash]
    # Without a stamp the vectors are never reused.
    stamp = (_index_stamp(model, doc_id, [(c.chunk_hash, c.embedding) for c in chunks])
             if same_model else None)

    # One convention for every stored document timestamp: naive UTC. Frontmatter
    # dates may carry an offset (e.g. "...Z"), file mtimes are local wall-clock time.
    if doc.created_at is not None:
        normalised = document_datetime_to_naive_utc(doc.created_at)
        if normalised is not None:
            doc.created_at = normalised
    doc_ts = doc.created_at.isoformat() if doc.created_at is not None else None
    for chunk in chunks:
        if chunk.timestamp is None and doc_ts is not None:
            chunk.timestamp = doc_ts

    # 4. Store metadata.
    db.upsert_document(doc, doc_id, index_stamp=stamp)
    db.add_chunks(chunks)

    # 4b. Extract entities per chunk and write the knowledge-graph nodes + edges.
    #     Edges are keyed by chunk_hash, so two entities in the same chunk co-occur;
    #     write_entities_for_doc clears this doc's prior edges first, so it is
    #     idempotent under re-ingest and deterministic (content-addressed ids). Each
    #     edge stores the confidence of the extractor rule that produced it.
    mentions = [
        (ent.name, ent.category, ch.chunk_hash, ent.context, ent.confidence)
        for ch in chunks
        for ent in _ENTITY_EXTRACTOR.extract(ch.text)
    ]
    db.write_entities_for_doc(doc_id, mentions)

    # 5. Only a *forced* re-ingest can reach here with vectors already present for this
    #    doc_id: doc_id is a pure function of content_hash, and step 1 returns early
    #    otherwise, so a new or edited document always has a doc_id nobody has indexed.
    #    Deleting unconditionally cost ~44% of ingest wall time at 1,200 docs and grew
    #    with index size, because a LanceDB delete rewrites fragments.
    if force:
        if flush is not None:
            flush()  # never let a buffered write land after this delete
        vector_store.delete(doc_id)

    status = "updated" if removed else "ingested"
    return (
        IngestResult(
            status=status,
            doc_id=doc_id,
            content_hash=doc.content_hash,
            n_chunks=len(chunks),
            removed_chunks=removed,
            reused_chunks=len(chunks) - len(changed),
            re_embedded_chunks=len(changed),
            chunks=chunks,
            doc_path=doc.path,
        ),
        chunks,
    )


def ingest_document(doc, db, vector_store, embedder, chunker, *, force: bool = False) -> IngestResult:
    """Ingest one document deterministically.

    ``db``/``vector_store``/``embedder``/``chunker`` are injected so this is unit
    testable and shared by every caller. Returns an :class:`IngestResult`.

    Writes this document's vectors immediately. To ingest many documents, prefer
    :func:`ingest_documents`, which is materially faster at scale.
    """
    result, chunks = _ingest_core(doc, db, vector_store, embedder, chunker, force)
    if chunks:
        vector_store.add(chunks)
    return result


def ingest_documents(docs, db, vector_store, embedder, chunker, *, force: bool = False,
                     batch_chunks: int = 2000, on_result=None, on_error=None):
    """Ingest many documents, amortising vector writes across a batch.

    Identical semantics to :func:`ingest_document` — both share :func:`_ingest_core` —
    but vectors are written once per ``batch_chunks`` accumulated chunks instead of
    once per document. Each LanceDB append creates a new dataset version and its cost
    grows with the number already indexed, so per-document appends make ingestion
    degrade super-linearly; batching collapses that term.

    Vectors are always flushed before returning, including on error, so the store is
    never left behind the metadata.

    ``on_result`` is called with each :class:`IngestResult` as it completes, so callers
    can report progress without waiting for the whole batch.

    ``on_error``, if given, receives ``(doc, exception)`` and the run continues with the
    next document — one unreadable file should not abandon a directory. Without it,
    exceptions propagate.
    """
    pending: List[Chunk] = []

    def flush():
        if pending:
            vector_store.add(list(pending))
            pending.clear()

    results = []
    try:
        for doc in docs:
            try:
                result, chunks = _ingest_core(doc, db, vector_store, embedder, chunker, force,
                                              flush=flush)
            except Exception as exc:  # noqa: BLE001 - caller decides the policy
                if on_error is None:
                    raise
                on_error(doc, exc)
                continue
            pending.extend(chunks)
            results.append(result)
            if on_result is not None:
                on_result(result)
            if len(pending) >= batch_chunks:
                flush()
    finally:
        flush()
    return results


def remove_document(db, vector_store, *, path: Optional[str] = None, content_hash: Optional[str] = None) -> int:
    """Remove document(s) and their chunks/vectors/metadata.

    Provide ``path`` (removes every version stored at that path — the delete-a-file
    case) or ``content_hash`` (removes one specific version). Returns the number of
    chunks purged.
    """
    if path is None and content_hash is None:
        raise ValueError("remove_document requires path or content_hash")

    hashes: List[str]
    if content_hash is not None:
        hashes = [content_hash]
    else:
        hashes = [d["content_hash"] for d in db.get_documents_by_path(path)]

    removed = 0
    for h in hashes:
        res = db.delete_document(h)
        if res:
            vector_store.delete(res["doc_id"])
            removed += len(res["chunk_ids"])
    return removed


def repair_chunk_links(db, vector_store, *, batch: int = 10_000) -> dict:
    """Add the SQLite chunk rows that stores written before T-102 lost.

    Before chunks were keyed by (chunk_id, doc_id), two documents holding the same text
    shared one SQLite row, owned by the document ingested last; deleting or editing
    that document then dropped the row while the other document's vectors stayed. The
    vector store always kept one row per document, so it is the record to repair from.

    For every vector row whose document still exists and has no SQLite row for that
    chunk, a row is added with the vector row's text, ``chunk_index = -1`` and NULL
    offsets: the chunk's position in that document was never stored (re-ingesting the
    file with ``--force`` restores it). Vector rows whose document no longer exists are
    counted as orphans and left as they are. Nothing is deleted; a second run adds 0.

    Returns ``{"added": int, "orphans": int}``.
    """
    rows = vector_store.chunk_rows()
    conn = db.get_connection()
    try:
        live = {r[0] for r in conn.execute("SELECT doc_id FROM documents")}
        have = set(conn.execute("SELECT chunk_id, doc_id FROM chunks").fetchall())
        missing, orphans = {}, 0
        for r in rows:
            key = (r["id"], r["doc_id"])
            if r["doc_id"] not in live:
                orphans += 1
            elif key not in have and key not in missing:
                missing[key] = r["text"]
        items = [(cid, did, -1, text, 0, None, None) for (cid, did), text in missing.items()]
        for i in range(0, len(items), batch):
            conn.executemany(
                "INSERT OR IGNORE INTO chunks (chunk_id, doc_id, chunk_index, text, token_count, "
                "start_offset, end_offset) VALUES (?, ?, ?, ?, ?, ?, ?)",
                items[i:i + batch],
            )
            conn.commit()
        return {"added": len(items), "orphans": orphans}
    finally:
        conn.close()
