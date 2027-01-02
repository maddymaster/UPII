"""Approval inbox: promote or reject staged ambient captures.

Shared by ``upii inbox`` and the HTTP API so both apply exactly the same consent
rules. Nothing here prints; callers turn the returned outcome into CLI output or
an HTTP response.
"""
import json
import os
from dataclasses import dataclass
from datetime import datetime
from typing import Dict, List, Optional

from upii.ambient.storage import StagingDB
from upii.core.types import Document

# Outcomes. Approve: APPROVED, ALREADY_APPROVED, WAS_REJECTED, DELETION_ACKNOWLEDGED,
# NO_CONTENT. Reject: REJECTED, ALREADY_REJECTED, WAS_APPROVED.
APPROVED = "approved"
ALREADY_APPROVED = "already_approved"
WAS_REJECTED = "was_rejected"
DELETION_ACKNOWLEDGED = "deletion_acknowledged"
NO_CONTENT = "no_content"
REJECTED = "rejected"
ALREADY_REJECTED = "already_rejected"
WAS_APPROVED = "was_approved"


@dataclass
class InboxResult:
    """Outcome of an inbox approve or reject operation."""

    outcome: str
    event: Dict
    chunks: int = 0
    tasks: int = 0
    content_hash: Optional[str] = None


def find_event(stg: StagingDB, event_id: str, *, exact: bool = False) -> Optional[Dict]:
    """Look an event up among ALL events (so re-approving is an idempotent no-op).
    The CLI accepts an id prefix; the API requires the full id (``exact=True``)."""
    for e in stg.get_all_events():
        if (e["event_id"] == event_id) if exact else e["event_id"].startswith(event_id):
            return e
    return None


def approve_event(stg: StagingDB, target: Dict) -> InboxResult:
    """Promote the staged content of ``target`` into long-term memory."""
    if target["status"] == "approved":
        return InboxResult(ALREADY_APPROVED, target)
    if target["status"] == "rejected":
        return InboxResult(WAS_REJECTED, target)

    # Deleted events carry no content to promote.
    if target["event_type"] == "deleted":
        stg.update_event_status(target["event_id"], "acknowledged")
        stg.log_audit("inbox", "acknowledge", {"event_id": target["event_id"], "reason": "deletion event"})
        return InboxResult(DELETION_ACKNOWLEDGED, target)

    # Pull the PINNED staged content the operator reviewed — not a fresh disk read.
    sdoc = stg.get_staging_doc_by_event(target["event_id"])
    if not sdoc or not (sdoc.get("parsed_content") or "").strip():
        stg.update_event_status(target["event_id"], "acknowledged")
        return InboxResult(NO_CONTENT, target)

    from upii.analysis.embeddings import Embedder
    from upii.analysis.nlp import TaskExtractor
    from upii.ingestion.chunker import RecursiveChunker
    from upii.ingestion.pipeline import ingest_document
    from upii.storage.db import DB
    from upii.storage.vector import LocalVectorStore

    db = DB()
    try:
        db.init_db()
    except Exception:
        pass

    # Reconstruct the Document from the staged record.
    try:
        metadata = json.loads(sdoc.get("metadata") or "{}")
    except Exception:
        metadata = {}
    ext = os.path.splitext(sdoc["file_path"])[1].lower().replace(".", "") or "note"
    doc_path = sdoc["file_path"]
    source_type = ext

    # A staged calendar event also goes to calendar_events, where the temporal signal
    # reads it. One .ics file stages one item per event, so each event gets its own
    # document path: otherwise approving the second event would replace the first
    # event's chunks as an edit of the same file.
    calendar_event_id = None
    if metadata.get("source_type") == "calendar":
        from upii.ambient.calendar_connector import promote_staged_event

        calendar_event_id = promote_staged_event(metadata, sdoc["file_path"], db)
        doc_path = f"{sdoc['file_path']}#{calendar_event_id}"
    elif metadata.get("source_type") == "email":
        # One .mbox file can stage multiple messages; give each message its own
        # stable document path (matching LocalLoader) so approving a second message
        # never overwrites the first message's chunks.
        msg_key = (
            (metadata.get("message_id") or "").strip().strip("<>")
            or sdoc["content_hash"][:16]
        )
        doc_path = f"{sdoc['file_path']}#{msg_key}"
        source_type = "email"

    doc = Document(
        path=doc_path,
        content_hash=sdoc["content_hash"],
        content=sdoc["parsed_content"],
        created_at=datetime.now(),
        source_type=source_type,
        metadata=metadata,
    )

    # Promote to LTM via the shared deterministic pipeline (dedup + edit cleanup).
    result = ingest_document(doc, db, LocalVectorStore(), Embedder(), RecursiveChunker())
    chunks = result.chunks or []

    # Extract tasks, same as explicit ingest, so the auto-task beat works for ambient too.
    tasks = TaskExtractor().extract(chunks)
    if tasks:
        db.add_tasks(tasks)

    stg.update_event_status(target["event_id"], "approved")
    if sdoc.get("staging_id"):
        stg.update_staging_status(sdoc["staging_id"], "approved")
    details = {
        "event_id": target["event_id"],
        "file_path": sdoc["file_path"],
        "chunks": len(chunks),
        "tasks": len(tasks),
    }
    if calendar_event_id is not None:
        details["calendar_event_id"] = calendar_event_id
    stg.log_audit("inbox", "approve", details)

    try:
        from upii.analysis.metrics import MetricsCollector
        MetricsCollector().track_passive_ingest(1)
    except Exception:
        pass
    return InboxResult(APPROVED, target, chunks=len(chunks), tasks=len(tasks),
                       content_hash=sdoc["content_hash"])


def _purge_staged_content(stg: StagingDB, event_id: str) -> None:
    """Clear what a rejected capture staged: its parsed content and its metadata.

    The rows themselves stay for the audit trail (event id, file path, content hash,
    status). Of the metadata only ``source_type`` is kept, so the inbox can still show
    where the item came from; everything else (calendar title, times and attendees,
    file frontmatter) is removed with the content.
    """
    import sqlite3

    conn = sqlite3.connect(stg.db_path)
    try:
        # Zero the freed bytes too, so the old content is not left in free pages.
        conn.execute("PRAGMA secure_delete = ON")
        rows = conn.execute(
            "SELECT staging_id, metadata FROM staging_docs WHERE source_event_id = ?",
            (event_id,)).fetchall()
        for staging_id, raw in rows:
            try:
                meta = json.loads(raw) if raw else {}
            except ValueError:
                meta = {}
            kept = {}
            if isinstance(meta, dict) and isinstance(meta.get("source_type"), str):
                kept["source_type"] = meta["source_type"]
            conn.execute(
                "UPDATE staging_docs SET parsed_content = NULL, metadata = ?, status = 'rejected' "
                "WHERE staging_id = ?", (json.dumps(kept), staging_id))
        conn.commit()
    finally:
        conn.close()


def reject_event(stg: StagingDB, target: Dict) -> InboxResult:
    """Mark ``target`` rejected and purge what it staged.

    The event row, the staging row (path, content hash, status) and the audit log are
    kept; the staged content and its metadata are cleared (see _purge_staged_content).
    Rejecting an already rejected item purges it again, which also clears items
    rejected before purging existed."""
    if target["status"] == "rejected":
        _purge_staged_content(stg, target["event_id"])
        return InboxResult(ALREADY_REJECTED, target)
    if target["status"] == "approved":
        return InboxResult(WAS_APPROVED, target)

    _purge_staged_content(stg, target["event_id"])
    stg.update_event_status(target["event_id"], "rejected")
    stg.log_audit("inbox", "reject", {
        "event_id": target["event_id"],
        "file_path": target["file_path"],
    })
    return InboxResult(REJECTED, target)


def list_pending(stg: StagingDB) -> List[Dict]:
    """Pending captures with their staged content hash (``None`` for deletions)."""
    out = []
    for e in stg.get_pending_events():
        sdoc = stg.get_staging_doc_by_event(e["event_id"])
        out.append({**e, "content_hash": sdoc.get("content_hash") if sdoc else None})
    return out
