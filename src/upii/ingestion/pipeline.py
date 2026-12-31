"""Single, deterministic ingest/remove code path.

Every place that promotes content into long-term memory (the `ingest` command, the
`watch`-approve flow, the demo seed) goes through here, so the dedup / edit / delete
semantics are defined once:

- **dedup**   — re-ingesting unchanged bytes is a no-op (same ``content_hash`` present).
                A second file with the same bytes is recorded as another path of the
                one stored document.
- **edit**    — a changed file keeps its path but gets a new ``content_hash``; the prior
                version at that path (chunks + vectors + metadata) is removed first.
- **delete**  — removing a file purges its chunks, vectors and metadata, unless another
                file still holds the same bytes.
- **repair**  — a document whose vectors were never written (a failed or killed ingest)
                is indexed again by the next ingest instead of being skipped.

Identity is content-addressed throughout: ``doc_id = doc_id_for(content_hash)`` and the
chunk id is a pure function of (chunk text, chunker config). Storage is therefore a pure
function of the corpus + config — re-ingesting converges to an identical state.
"""

from dataclasses import dataclass
from typing import List, Optional, Set, Tuple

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


def _purge_prior_versions(doc: Document, db, vector_store, before_delete=None) -> Tuple[int, int]:
    """Remove any document previously stored at ``doc.path`` whose content differs.

    Returns ``(versions, chunks)``: how many earlier versions this path let go of, and
    how many stale chunks were purged. This is the edit path: same source path, new
    content hash. A version that another file still holds only loses this path.

    ``before_delete`` is called at most once, immediately before the first deletion.
    A batch caller uses it to flush buffered vector writes first: a pending write for
    a document we are about to delete would otherwise land *after* the delete and
    resurrect its vectors.
    """
    versions = removed = 0
    for prior in db.get_documents_by_path(doc.path):
        if prior["content_hash"] == doc.content_hash:
            continue
        versions += 1
        if db.release_document_path(prior["doc_id"], doc.path):
            continue
        if before_delete is not None:
            before_delete()
            before_delete = None
        res = db.delete_document(prior["content_hash"])
        if res:
            vector_store.delete(res["doc_id"])
            removed += len(res["chunk_ids"])
    return versions, removed


def _ingest_core(doc, db, vector_store, embedder, chunker, force, flush=None, in_flight=()):
    """Dedup, purge, chunk, embed and write metadata for one document.

    Returns ``(result, chunks_to_index)``. Writing those chunks to the vector store,
    then calling ``db.mark_indexed``, is the caller's job, which is what lets a batch
    caller amortise vector writes while keeping the dedup / edit / delete semantics
    defined exactly once, here.

    ``flush`` (batch callers only) writes out any buffered vectors; it is invoked
    before anything is deleted, so a buffered write can never resurrect deleted rows.
    ``in_flight`` holds the doc_ids whose vectors are still in that buffer: they are
    unindexed, but not because an earlier ingest failed.
    """
    doc_id = doc_id_for(doc.content_hash)
    doc.doc_id = doc_id

    stored = db.get_document_by_hash(doc.content_hash)
    repair = stored is not None and doc_id not in in_flight and db.is_unindexed(doc_id)

    # 1. Dedup: identical bytes already stored -> nothing to write. The file may still
    #    be new here (a copy) or have held something else before (an edit that made it
    #    match another file), so record its path and drop its prior version.
    if stored is not None and not force and not repair:
        if stored.path != doc.path:
            db.add_document_path(doc_id, doc.path)
        versions, removed = _purge_prior_versions(doc, db, vector_store, before_delete=flush)
        return IngestResult(status="updated" if versions else "skipped", doc_id=doc_id,
                            content_hash=doc.content_hash, removed_chunks=removed,
                            doc_path=doc.path), []

    # 2. Edit: drop any prior version of this file before writing the new one.
    versions, removed = _purge_prior_versions(doc, db, vector_store, before_delete=flush)
    if repair:
        # The interrupted run may already have extracted tasks; the caller does it again.
        db.delete_tasks_for_doc(doc_id)

    # 3. Chunk + embed.
    chunks = chunker.chunk(doc)
    texts = [c.text for c in chunks]
    embeddings = embedder.embed(texts) if texts else []
    # One convention for every stored document timestamp: naive UTC. Frontmatter
    # dates may carry an offset (e.g. "...Z"), file mtimes are local wall-clock time.
    if doc.created_at is not None:
        normalised = document_datetime_to_naive_utc(doc.created_at)
        if normalised is not None:
            doc.created_at = normalised
    doc_ts = doc.created_at.isoformat() if doc.created_at is not None else None
    for i, chunk in enumerate(chunks):
        chunk.embedding = embeddings[i]
        if chunk.timestamp is None and doc_ts is not None:
            chunk.timestamp = doc_ts

    # 4. Store metadata.
    db.upsert_document(doc, doc_id)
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

    # 5. Only a forced re-ingest or a repair can reach here with vectors already present
    #    for this doc_id: doc_id is a pure function of content_hash, and step 1 returns
    #    early otherwise, so a new or edited document always has a doc_id nobody has indexed.
    #    Deleting unconditionally cost ~44% of ingest wall time at 1,200 docs and grew
    #    with index size, because a LanceDB delete rewrites fragments.
    if force or repair:
        if flush is not None:
            flush()  # never let a buffered write land after this delete
        vector_store.delete(doc_id)

    status = "updated" if versions else "ingested"
    return (
        IngestResult(
            status=status,
            doc_id=doc_id,
            content_hash=doc.content_hash,
            n_chunks=len(chunks),
            removed_chunks=removed,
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
    if result.chunks is not None:
        db.mark_indexed([result.doc_id])
    return result


def ingest_documents(docs, db, vector_store, embedder, chunker, *, force: bool = False,
                     batch_chunks: int = 2000, on_result=None, on_error=None):
    """Ingest many documents, amortising vector writes across a batch.

    Identical semantics to :func:`ingest_document` — both share :func:`_ingest_core` —
    but vectors are written once per ``batch_chunks`` accumulated chunks instead of
    once per document. Each LanceDB append creates a new dataset version and its cost
    grows with the number already indexed, so per-document appends make ingestion
    degrade super-linearly; batching collapses that term.

    Vectors are always flushed before returning, including on error. If a flush fails or
    the process is killed first, the affected documents stay marked unindexed and the
    next ingest of the same files indexes them again.

    ``on_result`` is called with each :class:`IngestResult` as it completes, so callers
    can report progress without waiting for the whole batch.

    ``on_error``, if given, receives ``(doc, exception)`` and the run continues with the
    next document — one unreadable file should not abandon a directory. Without it,
    exceptions propagate.
    """
    pending: List[Chunk] = []
    in_flight: Set[str] = set()  # doc_ids stored in SQLite whose vectors are in `pending`

    def flush():
        if pending:
            vector_store.add(list(pending))
            pending.clear()
        if in_flight:
            db.mark_indexed(sorted(in_flight))
            in_flight.clear()

    results = []
    try:
        for doc in docs:
            try:
                result, chunks = _ingest_core(doc, db, vector_store, embedder, chunker, force,
                                              flush=flush, in_flight=in_flight)
            except Exception as exc:  # noqa: BLE001 - caller decides the policy
                if on_error is None:
                    raise
                on_error(doc, exc)
                continue
            pending.extend(chunks)
            if result.chunks is not None:
                in_flight.add(result.doc_id)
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
    case; a version another file still holds only loses this path) or ``content_hash`` (removes one specific version). Returns the number of
    chunks purged.
    """
    if path is None and content_hash is None:
        raise ValueError("remove_document requires path or content_hash")

    hashes: List[str]
    if content_hash is not None:
        hashes = [content_hash]
    else:
        hashes = [d["content_hash"] for d in db.get_documents_by_path(path)
                  if not db.release_document_path(d["doc_id"], path)]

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
