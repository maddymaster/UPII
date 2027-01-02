# UPII v0.5 Data Model & Contracts

This document defines the durable data contracts for UPII v0.5, using SQLite as the single source of truth for metadata and LanceDB for vectors.

## 1. Schema Overview

The database uses `integers` for internal primary keys where possible for performance, but UUIDs (text) are acceptable if distributed generation is needed later. For v0.5 Local, we stick to standard SQLite `INTEGER PRIMARY KEY` for rowids or `TEXT` UUIDs if explicit IDs are preferred. Given the "content addressing" requirement, we use hashes as logical keys often.

We will use `TEXT` (UUID v4) for IDs to allow easier decoupled generation in Python.

### Tables
1.  `documents`
2.  `chunks`
3.  `tasks`
4.  `query_logs`
5.  `schema_migrations`

---

## 2. DDL Statements

```sql
PRAGMA foreign_keys = ON;

-- 1. Migration/Version Tracking
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    description TEXT NOT NULL
);

-- 2. Documents
-- Invariant: content_hash is unique per file content. deduplication happens here.
CREATE TABLE IF NOT EXISTS documents (
    doc_id TEXT PRIMARY KEY,                  -- UUID v4
    source_path TEXT NOT NULL,                -- Absolute path on disk
    source_type TEXT NOT NULL,                -- 'pdf', 'txt', 'md', 'note'
    created_at DATETIME,                      -- File creation time (OS)
    modified_at DATETIME,                     -- File modification time (OS)
    ingestion_time DATETIME DEFAULT CURRENT_TIMESTAMP,
    content_hash TEXT NOT NULL UNIQUE,       -- SHA-256 of full content. Integrity check.
    metadata JSON                             -- Flexible extra fields
);

CREATE INDEX idx_docs_hash ON documents(content_hash);
CREATE INDEX idx_docs_path ON documents(source_path);

-- 3. Chunks
-- Invariant: chunk_id maps 1:1 to a record in the Vector Store (LanceDB)
CREATE TABLE IF NOT EXISTS chunks (
    chunk_id TEXT PRIMARY KEY,                -- UUID v4, used as 'id' in LanceDB
    doc_id TEXT NOT NULL,
    chunk_index INTEGER NOT NULL,             -- Ordering 0..N within doc
    text TEXT NOT NULL,                       -- Explicit content storage
    token_count INTEGER,                      -- For context window calculations
    start_offset INTEGER,                     -- Byte/Char offset start
    end_offset INTEGER,                       -- Byte/Char offset end
    FOREIGN KEY(doc_id) REFERENCES documents(doc_id) ON DELETE CASCADE
);

CREATE INDEX idx_chunks_doc ON chunks(doc_id);

-- 4. Tasks
-- Extracted actionable items from memory
CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,                 -- UUID v4
    chunk_id TEXT,                            -- Provenance
    description TEXT NOT NULL,
    status TEXT DEFAULT 'pending',            -- 'pending', 'done', 'archived'
    due_date DATETIME,                        -- Nullable
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY(chunk_id) REFERENCES chunks(chunk_id) ON DELETE SET NULL
);

-- 5. Query Logs
-- Local auditing and improvement
CREATE TABLE IF NOT EXISTS query_logs (
    query_id TEXT PRIMARY KEY,                -- UUID v4
    query_text TEXT NOT NULL,
    timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
    latency_ms INTEGER,
    result_count INTEGER
);
```

---

## 3. Interfaces & Invariants

### Document Invariants
1.  **Content Uniqueness**: `content_hash` MUST be unique. If a user ingests `note_A.txt` and `note_B.txt` containing identical text, only ONE `documents` row exists. Its `source_path`, `source_type` and `ingestion_time` are those of one of the files. Every path that holds stored content has one row in `document_paths`:
        ```sql
        CREATE TABLE IF NOT EXISTS document_paths (
            source_path TEXT PRIMARY KEY,       -- one current content per path
            content_hash TEXT NOT NULL,
            source_type TEXT NOT NULL,          -- from the file itself, never its metadata
            first_ingested_at TIMESTAMP NOT NULL
        );
        ```
    *   Editing or removing one of the files releases only its path. Every other path holding that content is then checked on disk; this happens only at such a release (an ingest with different content, or `remove_document`), not when unchanged files are ingested and not when a file is deleted on disk. A local file is released too when it can be read and is not a regular file or no longer hashes to the same `content_hash`, or when it is not found and its folder can be listed. If the file cannot be read, or it is not found and its folder cannot be listed or is missing (a permission error, a renamed or deleted folder), the path is kept and a warning is logged, so a whole deleted folder stays searchable until it is removed. Connector items (paths such as `<mbox>#<message-id>` or `<file>#<event-id>`) are not files and are kept without a check or a warning. Until a path is released, listings and filters use the document's recorded `source_path` and `source_type`. `remove_document(content_hash=...)` removes a version for every path without this check. If the document's own path was released, the first remaining path takes over with its own `source_type` and `first_ingested_at` as `ingestion_time` (`metadata` and `created_at` stay). The document is deleted when no path is left.
    *   A store without this table gets one row per distinct stored path, with the `source_type` and time the earlier version recorded, when it is first opened. The table is created and filled in one transaction, so after an interrupted first start the table is either absent, and the next start creates and fills it, or complete. Further copies are recorded when they are next ingested. An existing `document_paths` table is used as it is and not filled again, including one left by an unreleased draft.
    *   Known limits: a file that cannot be reached is not always told apart from a deleted one, and is then released, with its text and its tasks (including completed ones): a file replaced after its ingest by a link into a folder that is now offline, and a file on a disconnected drive whose empty mount folder stays behind. The files on disk are not touched; ingesting the file again brings its text back, but not the completed state of its tasks. A deleted file whose name contains `#` (for example `b#1.txt`) is taken for a connector item and stays searchable, with no warning; removing a symbolic link can leave the file it pointed to listed with the link's file type; wrong file types recorded by a forced ingest on an earlier version are carried over at the upgrade.
2.  **Immutability**: Once ingested, `documents.text` (implied via chunks) does not change. If a file changes, it is a NEW ingestion event (new hash). Old version might be pruned or kept as history (pruning preferred for v0.5).

### Chunk & Embedding Linkage
*   **Linkage Rule**: `chunks.chunk_id` == `VectorDB.id`.
*   **Consistency**: SQLite and LanceDB share no transaction. A document is listed in `unindexed_documents (doc_id TEXT PRIMARY KEY)` in the same transaction that stores its row, and removed from it once its vectors are written. A document still listed after a failed or killed ingest of this version is indexed again by the next ingest of that content with the same chunk settings, not skipped; its existing tasks are kept. A partly written vector batch, an interrupted delete, a forced batch of identical files, changed chunk settings and concurrent writers are not covered.
*   **Deletion**: Deleting a `document` cascades to `chunks` (SQL). Application logic must explicitly delete corresponding IDs from LanceDB using the list of deleted `chunk_id`s.

---

## 4. Migration Strategy

We use a simple integer-based migration system stored in `schema_migrations`.

**Workflow:**
1.  App startup checks `SELECT MAX(version) FROM schema_migrations`.
2.  Python code contains a registry of migration functions: `migrations = {1: apply_v1, 2: apply_v2}`.
3.  Execute all `ver > current_ver` in order locally.
4.  Update `schema_migrations`.

**Example (Python):**
```python
MIGRATIONS = [
    (1, "Initial Schema", "CREATE TABLE ..."),
    (2, "Add Task Due Date", "ALTER TABLE tasks ADD COLUMN ...")
]

def migrate(db):
    current = db.execute("SELECT MAX(version)...").fetchone()[0] or 0
    for ver, desc, sql in MIGRATIONS:
        if ver > current:
            db.execute(sql)
            db.execute("INSERT INTO schema_migrations ...", (ver, desc))
```
