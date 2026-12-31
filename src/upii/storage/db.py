import sqlite3
import json
import uuid
import hashlib
from contextlib import contextmanager, nullcontext
from typing import Optional, Dict, Any, List
from datetime import datetime
from upii.core.config import config
from upii.core.types import Document, Chunk, Task
from upii.core.errors import StorageError

# Chunk rows are keyed by (chunk_id, doc_id): a chunk id is a hash of its text only, so
# two documents holding the same text share the id, and each keeps its own row (its own
# position, and its own lifetime on delete or edit). chunk_index -1 with NULL offsets
# means "position unknown": rows added by repair_chunk_links for stores written before
# this key, whose position in that document was never stored. It is not a position.
CHUNKS_TABLE = """
            CREATE TABLE IF NOT EXISTS {name} (
                chunk_id TEXT NOT NULL,
                doc_id TEXT NOT NULL,
                chunk_index INTEGER NOT NULL,
                text TEXT NOT NULL,
                token_count INTEGER,
                start_offset INTEGER,
                end_offset INTEGER,
                PRIMARY KEY (chunk_id, doc_id),
                FOREIGN KEY(doc_id) REFERENCES documents(doc_id) ON DELETE CASCADE
            );
"""
TASKS_TABLE = """
            CREATE TABLE IF NOT EXISTS {name} (
                task_id TEXT PRIMARY KEY,
                description TEXT NOT NULL,
                status TEXT DEFAULT 'pending',
                source_chunk_id TEXT,
                source_doc_id TEXT,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY(source_chunk_id, source_doc_id)
                    REFERENCES chunks(chunk_id, doc_id) ON DELETE CASCADE
            );
"""

CHUNKS_V1 = 1
CHUNKS_V1_DESCRIPTION = "chunks keyed by (chunk_id, doc_id)"
# Migration of a store written before the composite key, run in one transaction by
# DB.init_db. Every row is copied; nothing is removed.
CHUNKS_V1_STEPS = [
    CHUNKS_TABLE.format(name="chunks_new"),
    """INSERT INTO chunks_new (chunk_id, doc_id, chunk_index, text, token_count, start_offset, end_offset)
       SELECT chunk_id, doc_id, chunk_index, text, token_count, start_offset, end_offset FROM chunks""",
    "DROP TABLE chunks",
    "ALTER TABLE chunks_new RENAME TO chunks",
    "CREATE INDEX IF NOT EXISTS idx_chunks_doc ON chunks(doc_id)",
    TASKS_TABLE.format(name="tasks_new"),
    """INSERT INTO tasks_new (task_id, description, status, source_chunk_id, source_doc_id, created_at)
       SELECT task_id, description, status, source_chunk_id, source_doc_id, created_at FROM tasks""",
    "DROP TABLE tasks",
    "ALTER TABLE tasks_new RENAME TO tasks",
    "CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status)",
]

_MAX_VARS = 500  # ids per IN (...) query, well under SQLite's variable limit

# Metadata key for the stamp of a document's vectors and the model that made them.
_INDEX_STAMP = "index_stamp"


class DB:
    """SQLite wrapper for metadata storage."""
    
    def __init__(self):
        self.path = config.db_path
    
    def get_connection(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path)

    @contextmanager
    def transaction(self, exclusive: bool = False):
        """One connection for several writes: all of them are committed, or none.

        With ``exclusive`` the database is locked before anything is written, so a reader
        or writer elsewhere stops the caller at the start and never at the commit."""
        conn = self.get_connection()
        try:
            if exclusive:
                try:
                    conn.execute("BEGIN EXCLUSIVE")
                except sqlite3.Error as e:
                    raise StorageError(f"The database is in use; nothing was changed: {e}")
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _writer(self, conn: Optional[sqlite3.Connection]):
        """The caller's open transaction, or a new one for a single write."""
        return self.transaction() if conn is None else nullcontext(conn)

    def init_db(self):
        """Initialize tables based on data model."""
        conn = self.get_connection()
        cursor = conn.cursor()
        
        # Schema definition from data_model.md
        schema = [
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version INTEGER PRIMARY KEY,
                applied_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                description TEXT NOT NULL
            );
            """,
            """
            CREATE TABLE IF NOT EXISTS documents (
                doc_id TEXT PRIMARY KEY,
                source_path TEXT NOT NULL,
                source_type TEXT NOT NULL,
                created_at DATETIME,
                modified_at DATETIME,
                ingestion_time DATETIME DEFAULT CURRENT_TIMESTAMP,
                content_hash TEXT NOT NULL UNIQUE,
                metadata JSON
            );
            """,
            "CREATE INDEX IF NOT EXISTS idx_docs_hash ON documents(content_hash);",
            "CREATE INDEX IF NOT EXISTS idx_docs_path ON documents(source_path);",
            CHUNKS_TABLE.format(name="chunks"),
            "CREATE INDEX IF NOT EXISTS idx_chunks_doc ON chunks(doc_id);",
            TASKS_TABLE.format(name="tasks"),
            "CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);",
            # Calendar Events (Temporal Memory)
            """
            CREATE TABLE IF NOT EXISTS calendar_events (
                event_id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                start_time TIMESTAMP NOT NULL,
                end_time TIMESTAMP NOT NULL,
                participants JSON,
                source_file TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            """,
            "CREATE INDEX IF NOT EXISTS idx_calendar_start ON calendar_events(start_time);",
            # Entity Knowledge Graph
            """
            CREATE TABLE IF NOT EXISTS entities (
                entity_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                category TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(name, category)
            );
            """,
            """
            CREATE TABLE IF NOT EXISTS entity_edges (
                edge_id TEXT PRIMARY KEY,
                entity_id TEXT NOT NULL,
                chunk_hash TEXT NOT NULL,
                source_doc_id TEXT NOT NULL,
                confidence REAL,
                context TEXT,
                FOREIGN KEY(entity_id) REFERENCES entities(entity_id)
            );
            """,
            "CREATE INDEX IF NOT EXISTS idx_edges_entity ON entity_edges(entity_id);",
            "CREATE INDEX IF NOT EXISTS idx_edges_chunk ON entity_edges(chunk_hash);",
            # Metrics - Local Telemetry
            """
            CREATE TABLE IF NOT EXISTS daily_metrics (
                date DATE PRIMARY KEY,
                queries_count INTEGER DEFAULT 0,
                explicit_ingest_count INTEGER DEFAULT 0,
                passive_ingest_count INTEGER DEFAULT 0,
                total_docs_count INTEGER DEFAULT 0,
                db_size_mb REAL DEFAULT 0.0
            );
            """,
            # MCP egress audit log — every tool call an MCP client makes is
            # recorded locally (timestamp, tool, query, chunk ids returned). This
            # is the seed of the future egress audit log; nothing leaves the box.
            """
            CREATE TABLE IF NOT EXISTS mcp_call_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts DATETIME DEFAULT CURRENT_TIMESTAMP,
                tool TEXT NOT NULL,
                query TEXT,
                chunk_ids JSON,
                result_count INTEGER DEFAULT 0
            );
            """,
            "CREATE INDEX IF NOT EXISTS idx_mcp_log_ts ON mcp_call_log(ts);",
        ]
        
        try:
            for statement in schema:
                cursor.execute(statement)
            conn.commit()
        except sqlite3.Error as e:
            raise StorageError(f"Failed to init DB: {e}")
        finally:
            conn.close()
        self._migrate_chunks_v1()

    @staticmethod
    def _chunks_key(cur) -> List[str]:
        cols = cur.execute("PRAGMA table_info(chunks)").fetchall()
        return [c[1] for c in sorted((c for c in cols if c[5]), key=lambda c: c[5])]

    def _migrate_chunks_v1(self) -> None:
        """Key chunks by (chunk_id, doc_id) in a store written before that key.

        One transaction (BEGIN IMMEDIATE, so a second process starting at the same
        time waits, then sees the version row and does nothing). On any error it rolls
        back completely and the store is as it was; the next start tries again.
        """
        conn = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        try:
            done = conn.execute(
                "SELECT 1 FROM schema_migrations WHERE version = ?", (CHUNKS_V1,)
            ).fetchone()
            if done:
                return
            conn.execute("BEGIN IMMEDIATE")
            try:
                if not conn.execute(
                    "SELECT 1 FROM schema_migrations WHERE version = ?", (CHUNKS_V1,)
                ).fetchone():
                    if self._chunks_key(conn) != ["chunk_id", "doc_id"]:
                        for step in CHUNKS_V1_STEPS:
                            conn.execute(step)
                    conn.execute(
                        "INSERT INTO schema_migrations (version, description) VALUES (?, ?)",
                        (CHUNKS_V1, CHUNKS_V1_DESCRIPTION),
                    )
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        except sqlite3.Error as e:
            raise StorageError(f"Failed to migrate chunks to {CHUNKS_V1_DESCRIPTION}: {e}")
        finally:
            conn.close()

    def chunk_owners(self, chunk_ids: List[str]) -> Dict[str, str]:
        """The document each chunk is cited from: among the stored documents holding the
        chunk, the one ingested earliest, then the lowest doc_id. Chunks with no row are
        left out (the caller falls back to the vector hits)."""
        owners: Dict[str, str] = {}
        ids = list(dict.fromkeys(chunk_ids))
        if not ids:
            return owners
        conn = self.get_connection()
        try:
            for i in range(0, len(ids), _MAX_VARS):
                part = ids[i:i + _MAX_VARS]
                rows = conn.execute(
                    f"""SELECT c.chunk_id, c.doc_id
                          FROM chunks c JOIN documents d ON d.doc_id = c.doc_id
                         WHERE c.chunk_id IN ({",".join("?" * len(part))})
                         ORDER BY c.chunk_id, d.ingestion_time, c.doc_id""",
                    part,
                ).fetchall()
                for chunk_id, doc_id in rows:
                    owners.setdefault(chunk_id, doc_id)
            return owners
        finally:
            conn.close()

    def get_document_by_hash(self, content_hash: str) -> Optional[Document]:
        conn = self.get_connection()
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        
        cursor.execute("SELECT * FROM documents WHERE content_hash = ?", (content_hash,))
        row = cursor.fetchone()
        conn.close()
        
        if row:
            return Document(
                path=row['source_path'],
                content_hash=row['content_hash'],
                content="", # We don't load full content here usually
                created_at=row['created_at'], # Need parsing strings back to datetime in real app if strictly typed
                metadata=json.loads(row['metadata']) if row['metadata'] else {},
                source_type=row['source_type']
            )
        return None

    def get_document_by_id(self, doc_id: str) -> Optional[Dict[str, Any]]:
        """Return ``{doc_id, source_path, source_type, content_hash}`` for a doc, or ``None``.

        Used by the MCP layer to map a retrieved chunk (whose ``doc_hash`` is the
        document's ``doc_id``) back to its human-readable path and its source_type
        for consent filtering. Read-only.
        """
        conn = self.get_connection()
        conn.row_factory = sqlite3.Row
        try:
            cur = conn.cursor()
            cur.execute(
                "SELECT doc_id, source_path, source_type, content_hash FROM documents WHERE doc_id = ?",
                (doc_id,),
            )
            row = cur.fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def list_documents(self) -> List[Dict[str, Any]]:
        """Every ingested document as ``{doc_id, path, content_hash, source_type,
        ingestion_time}``, ordered by path then hash (deterministic). Read-only."""
        conn = self.get_connection()
        conn.row_factory = sqlite3.Row
        try:
            cur = conn.cursor()
            cur.execute(
                "SELECT doc_id, source_path AS path, content_hash, source_type, ingestion_time "
                "FROM documents ORDER BY source_path, content_hash"
            )
            return [dict(row) for row in cur.fetchall()]
        finally:
            conn.close()

    def get_source_summary(self) -> List[Dict[str, Any]]:
        """Per-source_type transparency rollup for ``upii_list_sources``.

        Returns ``[{source, doc_count, chunk_count, last_updated}]`` ordered by
        source name. ``last_updated`` is the most recent of ``modified_at`` /
        ``ingestion_time`` / ``created_at`` across the source's documents. Read-only.
        """
        conn = self.get_connection()
        conn.row_factory = sqlite3.Row
        try:
            cur = conn.cursor()
            cur.execute(
                """
                SELECT d.source_type AS source,
                       COUNT(DISTINCT d.doc_id) AS doc_count,
                       COUNT(c.chunk_id) AS chunk_count,
                       MAX(COALESCE(d.modified_at, d.ingestion_time, d.created_at)) AS last_updated
                FROM documents d
                LEFT JOIN chunks c ON c.doc_id = d.doc_id
                GROUP BY d.source_type
                ORDER BY d.source_type
                """
            )
            return [dict(row) for row in cur.fetchall()]
        finally:
            conn.close()

    def log_mcp_call(self, tool: str, query: Optional[str], chunk_ids: List[str]) -> None:
        """Append one MCP tool call to the local egress audit log.

        Best-effort: a logging failure must never fail the tool call itself.
        """
        try:
            conn = self.get_connection()
            cur = conn.cursor()
            cur.execute(
                "INSERT INTO mcp_call_log (tool, query, chunk_ids, result_count) VALUES (?, ?, ?, ?)",
                (tool, query, json.dumps(list(chunk_ids)), len(chunk_ids)),
            )
            conn.commit()
            conn.close()
        except sqlite3.Error:
            pass

    def get_mcp_call_log(self, limit: int = 50) -> List[Dict[str, Any]]:
        """Most-recent MCP tool calls (newest first) for ``upii metrics`` / tests."""
        conn = self.get_connection()
        conn.row_factory = sqlite3.Row
        try:
            cur = conn.cursor()
            cur.execute(
                "SELECT id, ts, tool, query, chunk_ids, result_count "
                "FROM mcp_call_log ORDER BY id DESC LIMIT ?",
                (limit,),
            )
            out = []
            for row in cur.fetchall():
                d = dict(row)
                try:
                    d["chunk_ids"] = json.loads(d["chunk_ids"]) if d["chunk_ids"] else []
                except (TypeError, ValueError):
                    d["chunk_ids"] = []
                out.append(d)
            return out
        finally:
            conn.close()

    def get_index_stamp(self, doc_id: str) -> Optional[str]:
        """The stamp :meth:`upsert_document` stored for a document, or ``None``."""
        conn = self.get_connection()
        try:
            row = conn.execute("SELECT metadata FROM documents WHERE doc_id = ?",
                               (doc_id,)).fetchone()
            metadata = json.loads(row[0]) if row and row[0] else None
            return metadata.get(_INDEX_STAMP) if isinstance(metadata, dict) else None
        except ValueError:
            return None  # unreadable metadata counts as no stamp
        finally:
            conn.close()

    def upsert_document(self, doc: Document, doc_id: str, index_stamp: Optional[str] = None,
                        conn: Optional[sqlite3.Connection] = None) -> str:
        """Store a document row. ``index_stamp`` records what its vectors were made with;
        it is kept in the metadata and replaces any value the file itself brought.
        Storing the same content again refreshes its metadata."""
        metadata = dict(doc.metadata or {})
        metadata.pop(_INDEX_STAMP, None)
        if index_stamp is not None:
            metadata[_INDEX_STAMP] = index_stamp
        try:
            with self._writer(conn) as db:
                db.execute(
                    """
                    INSERT INTO documents (doc_id, source_path, source_type, created_at, content_hash, metadata)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(content_hash) DO UPDATE SET
                        source_path=excluded.source_path,
                        modified_at=CURRENT_TIMESTAMP,
                        metadata=excluded.metadata
                    """,
                    (
                        doc_id,
                        doc.path,
                        doc.source_type,
                        doc.created_at,
                        doc.content_hash,
                        json.dumps(metadata, default=str)
                    )
                )
            return doc_id
        except sqlite3.Error as e:
            raise StorageError(f"Failed to upsert document: {e}")

    def add_chunks(self, chunks: List[Chunk], replace_doc_id: Optional[str] = None,
                   conn: Optional[sqlite3.Connection] = None):
        """Store chunk rows. With ``replace_doc_id``, that document's existing rows are
        dropped in the same transaction, so none from an earlier chunking stay behind, and
        its tasks move to the chunk that now holds their text."""
        rows = [
            (c.chunk_hash, c.doc_hash, c.index, c.text, 0, c.start_char, c.end_char)
            for c in chunks
        ]
        try:
            with self._writer(conn) as db:
                if replace_doc_id is not None:
                    self._move_tasks(db, replace_doc_id, chunks)
                    db.execute("DELETE FROM chunks WHERE doc_id = ?", (replace_doc_id,))
                db.executemany(
                    """
                    INSERT OR REPLACE INTO chunks (chunk_id, doc_id, chunk_index, text, token_count, start_offset, end_offset)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    rows,
                )
        except sqlite3.Error as e:
            raise StorageError(f"Failed to add chunks: {e}")

    @staticmethod
    def _move_tasks(db: sqlite3.Connection, doc_id: str, chunks: List[Chunk]) -> None:
        """Point a document's tasks at its new chunks, keeping their id and status.

        A task goes to the chunk that now lists its line. One that no line matches stays
        where it is, or moves to the nearest chunk, preferring those that hold its words."""
        if not db.execute("SELECT 1 FROM chunks WHERE doc_id = ? LIMIT 1", (doc_id,)).fetchone():
            return  # a new document: nothing to move
        if not chunks:
            db.execute("DELETE FROM tasks WHERE source_doc_id = ?", (doc_id,))
            return
        from upii.analysis.nlp import TaskExtractor

        stored = _stored_tasks(db, doc_id)
        pairs, _ = _pair_tasks(TaskExtractor().extract(chunks), stored)
        moved = {old[0]: task.source_chunk_id for task, old in pairs}
        new_ids = {c.chunk_hash for c in chunks}
        for task_id, description, chunk_id, start, end in stored:
            if task_id not in moved and chunk_id not in new_ids:
                moved[task_id] = max(
                    [c for c in chunks if description in c.text] or chunks,
                    key=lambda c: min(c.end_char, end or 0) - max(c.start_char, start or 0),
                ).chunk_hash
        db.executemany("UPDATE tasks SET source_chunk_id = ? WHERE task_id = ?",
                       [(chunk_id, task_id) for task_id, chunk_id in moved.items()])

    def get_documents_by_path(self, source_path: str) -> List[Dict[str, str]]:
        """Return [{doc_id, content_hash}] for every document stored at a path.

        Used by the edit path: a changed file keeps its ``source_path`` but gets a
        new ``content_hash``, so we look up prior versions by path to clean them up.
        """
        conn = self.get_connection()
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        try:
            cursor.execute(
                "SELECT doc_id, content_hash FROM documents WHERE source_path = ?",
                (source_path,),
            )
            return [
                {"doc_id": row["doc_id"], "content_hash": row["content_hash"]}
                for row in cursor.fetchall()
            ]
        finally:
            conn.close()

    def get_chunk_ids_for_doc(self, doc_id: str) -> List[str]:
        """Return the chunk ids belonging to a document."""
        conn = self.get_connection()
        cursor = conn.cursor()
        try:
            cursor.execute("SELECT chunk_id FROM chunks WHERE doc_id = ?", (doc_id,))
            return [row[0] for row in cursor.fetchall()]
        finally:
            conn.close()

    def delete_document(self, content_hash: str,
                        conn: Optional[sqlite3.Connection] = None) -> Optional[Dict[str, Any]]:
        """Remove a document and everything anchored to it, by content hash.

        Deletes the document row, its chunks, and any entity edges / tasks that
        referenced it. (FK cascades are not enabled per-connection, so we delete
        explicitly.) Returns ``{"doc_id", "chunk_ids"}`` so the caller can purge the
        matching vectors, or ``None`` if no such document exists.
        """
        try:
            with self._writer(conn) as db:
                row = db.execute("SELECT doc_id FROM documents WHERE content_hash = ?",
                                 (content_hash,)).fetchone()
                if not row:
                    return None
                doc_id = row[0]
                chunk_ids = [r[0] for r in db.execute(
                    "SELECT chunk_id FROM chunks WHERE doc_id = ?", (doc_id,))]
                db.execute("DELETE FROM entity_edges WHERE source_doc_id = ?", (doc_id,))
                db.execute("DELETE FROM tasks WHERE source_doc_id = ?", (doc_id,))
                db.execute("DELETE FROM chunks WHERE doc_id = ?", (doc_id,))
                db.execute("DELETE FROM documents WHERE doc_id = ?", (doc_id,))
                return {"doc_id": doc_id, "chunk_ids": chunk_ids}
        except sqlite3.Error as e:
            raise StorageError(f"Failed to delete document: {e}")

    def get_chunks_by_author(self, author: str, limit: int = 3) -> List[str]:
        """Return chunk texts from documents whose metadata.author == author.

        Used by `write` to ground tone/style in the user's own writing.
        """
        conn = self.get_connection()
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        try:
            cursor.execute(
                """
                SELECT c.text AS text
                FROM chunks c
                JOIN documents d ON c.doc_id = d.doc_id
                WHERE json_extract(d.metadata, '$.author') = ?
                ORDER BY d.ingestion_time DESC
                LIMIT ?
                """,
                (author, limit),
            )
            return [row['text'] for row in cursor.fetchall()]
        except sqlite3.Error:
            return []
        finally:
            conn.close()

    def add_tasks(self, tasks: List[Task]):
        """Store tasks. One that is already stored is left as it is, so a forced ingest
        neither repeats it nor resets its status. Each stored task stands for one new one:
        the one at its place in the document, or else in its chunk, with the same words."""
        try:
            with self.transaction() as db:
                new = []
                for doc_id in {t.source_doc_id for t in tasks}:
                    new += _pair_tasks([t for t in tasks if t.source_doc_id == doc_id],
                                       _stored_tasks(db, doc_id))[1]
                db.executemany(
                    "INSERT OR IGNORE INTO tasks (task_id, description, status, source_chunk_id, source_doc_id) VALUES (?, ?, ?, ?, ?)",
                    [(t.task_id, t.description, t.status, t.source_chunk_id, t.source_doc_id)
                     for t in new],
                )
        except sqlite3.Error as e:
            raise StorageError(f"Failed to add tasks: {e}")

    def get_tasks(self, status: Optional[str] = None, search: Optional[str] = None) -> List[Task]:
        conn = self.get_connection()
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        
        query = "SELECT * FROM tasks"
        params = []
        conditions = []
        
        if status:
            conditions.append("status = ?")
            params.append(status)
        if search:
            conditions.append("description LIKE ?")
            params.append(f"%{search}%")
            
        if conditions:
            query += " WHERE " + " AND ".join(conditions)
            
        cursor.execute(query, params)
        rows = cursor.fetchall()
        conn.close()
        
        return [
            Task(
                task_id=row['task_id'],
                description=row['description'],
                status=row['status'],
                source_chunk_id=row['source_chunk_id'],
                source_doc_id=row['source_doc_id'],
                created_at=row['created_at']
            )
            for row in rows
        ]
    
    def update_task_status(self, task_id: str, status: str):
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute("UPDATE tasks SET status = ? WHERE task_id = ?", (status, task_id))
        conn.commit()
        conn.close()
        
    def add_calendar_event(self, event: Dict) -> str:
        """Add a calendar event."""
        event_id = event.get("event_id", str(uuid.uuid4()))
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute(
                """INSERT OR REPLACE INTO calendar_events 
                   (event_id, title, start_time, end_time, participants, source_file)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    event_id, 
                    event["title"], 
                    event["start_time"], 
                    event["end_time"], 
                    json.dumps(event.get("participants", [])),
                    event.get("source_file", "")
                )
            )
            conn.commit()
            return event_id
        finally:
            conn.close()

    def get_calendar_events(self, start_date: str = None, end_date: str = None, limit: int = 10) -> List[Dict]:
        """Query calendar events by time range."""
        conn = self.get_connection()
        conn.row_factory = sqlite3.Row
        try:
            cur = conn.cursor()
            query = "SELECT * FROM calendar_events WHERE 1=1"
            params = []
            
            if start_date:
                query += " AND start_time >= ?"
                params.append(start_date)
            if end_date:
                query += " AND start_time <= ?"
                params.append(end_date)
                
            query += " ORDER BY start_time DESC LIMIT ?"
            params.append(limit)
            
            cur.execute(query, params)
            return [dict(row) for row in cur.fetchall()]
        finally:
            conn.close()

    @staticmethod
    def _entity_id(name: str, category: str) -> str:
        """Content-addressed entity id, so the same (name, category) always maps to
        the same id and an independent re-ingest of a corpus reproduces the same
        graph (upholds the 'same input -> same store' property)."""
        return hashlib.sha1(f"{name}\0{category}".encode("utf-8")).hexdigest()[:16]

    def add_entity(self, name: str, category: str) -> str:
        """Add or retrieve an entity. Idempotent; id is content-addressed."""
        entity_id = self._entity_id(name, category)
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute(
                "INSERT OR IGNORE INTO entities (entity_id, name, category) VALUES (?, ?, ?)",
                (entity_id, name, category),
            )
            conn.commit()
            return entity_id
        finally:
            conn.close()

    def write_entities_for_doc(self, doc_id: str, mentions,
                               conn: Optional[sqlite3.Connection] = None) -> int:
        """(Re)write the entity nodes + chunk edges for one document, idempotently.

        ``mentions`` is an iterable of ``(name, category, chunk_hash, context,
        confidence)``: the confidence of the extractor rule that matched (a 4-tuple
        without it is stored as 1.0). If one entity is linked to the same chunk more
        than once, the edge keeps the highest confidence, independent of order.
        Existing edges for ``doc_id`` are deleted first, so a forced re-ingest does
        not duplicate them; entity and edge ids are content-addressed, so re-writing
        identical mentions converges to the identical rows. Returns the edge count.

        Entity extraction never feeds a chunk hash, so this does not affect the
        determinism/reproducibility of chunking.
        """
        with self._writer(conn) as db:
            cur = db.cursor()
            cur.execute("DELETE FROM entity_edges WHERE source_doc_id = ?", (doc_id,))
            n = 0
            for mention in mentions:
                name, category, chunk_hash, context = mention[:4]
                confidence = float(mention[4]) if len(mention) > 4 else 1.0
                eid = self._entity_id(name, category)
                cur.execute(
                    "INSERT OR IGNORE INTO entities (entity_id, name, category) VALUES (?, ?, ?)",
                    (eid, name, category),
                )
                edge_id = hashlib.sha1(f"{eid}\0{chunk_hash}".encode("utf-8")).hexdigest()[:16]
                cur.execute(
                    """INSERT INTO entity_edges
                       (edge_id, entity_id, chunk_hash, source_doc_id, context, confidence)
                       VALUES (?, ?, ?, ?, ?, ?)
                       ON CONFLICT(edge_id) DO UPDATE
                       SET confidence = MAX(confidence, excluded.confidence)""",
                    (edge_id, eid, chunk_hash, doc_id, context, confidence),
                )
                n += 1
            return n

    def add_entity_edge(self, entity_id: str, chunk_hash: str, source_doc_id: str, context: str, confidence: float = 1.0):
        """Link an entity to a chunk."""
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            edge_id = str(uuid.uuid4())
            cur.execute(
                """INSERT INTO entity_edges (edge_id, entity_id, chunk_hash, source_doc_id, context, confidence)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (edge_id, entity_id, chunk_hash, source_doc_id, context, confidence)
            )
            conn.commit()
        finally:
            conn.close()

    def get_chunk_count(self) -> int:
        """Total number of distinct indexed chunks (used for entity IDF weighting)."""
        conn = self.get_connection()
        try:
            row = conn.execute("SELECT COUNT(DISTINCT chunk_id) FROM chunks").fetchone()
            return int(row[0]) if row and row[0] else 0
        finally:
            conn.close()

    def get_entity_edges(self, entity_name: str) -> List[Dict]:
        """Retrieve chunks linked to an entity name."""
        conn = self.get_connection()
        conn.row_factory = sqlite3.Row
        try:
            cur = conn.cursor()
            # Resolve the entity id. The extractor yields bare names ("Omega",
            # "Secret") while the graph often stores fuller names ("Project Omega",
            # "Project Secret"), so fall back to a substring match when the exact
            # name misses — otherwise the relational signal never fires in practice.
            cur.execute("SELECT entity_id FROM entities WHERE name = ?", (entity_name,))
            rows = cur.fetchall()
            if not rows and entity_name:
                cur.execute(
                    "SELECT entity_id FROM entities WHERE name LIKE ?",
                    (f"%{entity_name}%",),
                )
                rows = cur.fetchall()
            if not rows:
                return []
            
            entity_ids = [row['entity_id'] for row in rows]
            placeholders = ','.join('?' for _ in entity_ids)
            
            # LEFT JOIN so an edge is returned even when its chunk row is absent
            # (e.g. the source was removed, or the edge points at synthetic text).
            # Fall back to the edge's own stored ``context`` for the text, and to
            # ``source_doc_id`` for the doc, so the relational signal never silently
            # loses an edge to an INNER JOIN.
            query = f"""
                SELECT e.chunk_hash,
                       e.context,
                       e.source_doc_id,
                       e.confidence,
                       c.text AS chunk_text,
                       c.doc_id AS chunk_doc_id
                FROM entity_edges e
                LEFT JOIN chunks c ON e.chunk_hash = c.chunk_id
                                   AND c.doc_id = e.source_doc_id
                WHERE e.entity_id IN ({placeholders})
            """
            cur.execute(query, entity_ids)
            rows = []
            for row in cur.fetchall():
                d = dict(row)
                rows.append(
                    {
                        "chunk_hash": d["chunk_hash"],
                        "context": d["context"],
                        "text": d["chunk_text"] if d["chunk_text"] is not None else d["context"],
                        "doc_id": d["chunk_doc_id"] if d["chunk_doc_id"] is not None else d["source_doc_id"],
                        "confidence": d["confidence"] if d["confidence"] is not None else 1.0,
                    }
                )
            return rows
        finally:
            conn.close()

    def get_entities(self) -> List[Dict[str, Any]]:
        """Return every entity as ``{entity_id, name, category, degree}``.

        ``degree`` is the number of chunk edges anchored to the entity — used to
        size nodes in the knowledge-graph visualisation.
        """
        conn = self.get_connection()
        conn.row_factory = sqlite3.Row
        try:
            cur = conn.cursor()
            cur.execute(
                """
                SELECT e.entity_id, e.name, e.category,
                       COUNT(ed.edge_id) AS degree
                FROM entities e
                LEFT JOIN entity_edges ed ON ed.entity_id = e.entity_id
                GROUP BY e.entity_id, e.name, e.category
                ORDER BY e.category, e.name
                """
            )
            return [dict(row) for row in cur.fetchall()]
        finally:
            conn.close()

    def get_cooccurrence_edges(self) -> List[Dict[str, Any]]:
        """Return entity-entity co-occurrence edges as ``{source, target, weight}``.

        Two entities co-occur when their edges point at the same ``chunk_hash``;
        the ``weight`` is the number of distinct chunks in which both appear. Only
        unordered pairs (``source < target``) are returned so each edge is unique.
        """
        conn = self.get_connection()
        conn.row_factory = sqlite3.Row
        try:
            cur = conn.cursor()
            cur.execute(
                """
                SELECT a.entity_id AS source,
                       b.entity_id AS target,
                       COUNT(DISTINCT a.chunk_hash) AS weight
                FROM entity_edges a
                JOIN entity_edges b
                  ON a.chunk_hash = b.chunk_hash
                 AND a.entity_id < b.entity_id
                GROUP BY a.entity_id, b.entity_id
                """
            )
            return [dict(row) for row in cur.fetchall()]
        finally:
            conn.close()

    def wipe_entities(self):
        """Clear all entity data (Reversible action)."""
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute("DELETE FROM entity_edges")
            cur.execute("DELETE FROM entities")
            conn.commit()
        finally:
            conn.close()


def _stored_tasks(db: sqlite3.Connection, doc_id: str) -> List[tuple]:
    """A document's (task_id, description, chunk_id, chunk start, chunk end), in order."""
    return db.execute(
        """SELECT t.task_id, t.description, t.source_chunk_id, c.start_offset, c.end_offset
           FROM tasks t LEFT JOIN chunks c
             ON c.chunk_id = t.source_chunk_id AND c.doc_id = t.source_doc_id
           WHERE t.source_doc_id = ?
           ORDER BY c.end_offset, t.rowid""", (doc_id,)).fetchall()


def _pair_tasks(tasks: List[Task], stored: List[tuple]):
    """Pair one document's tasks one-to-one with its stored ones that have the same words.

    A task pairs with one whose chunk covers its place, or else with one in its own chunk.
    Going through both in document order pairs as many as possible. Returns the pairs
    and the tasks left over."""
    by_words = {}
    for old in stored:
        by_words.setdefault(old[1], []).append(old)

    def covers(t, old):
        _, _, _, start, end = old
        return None not in (t.place, start, end) and (
            start <= t.place and t.place + len(t.description) <= end)

    pairs, left = [], sorted(tasks, key=lambda t: -1 if t.place is None else t.place)
    for same in (covers, lambda t, old: old[2] == t.source_chunk_id):
        rest = []
        for t in left:
            olds = by_words.get(t.description, [])
            hit = next((old for old in olds if same(t, old)), None)
            if hit is None:
                rest.append(t)
            else:
                olds.remove(hit)
                pairs.append((t, hit))
        left = rest
    return pairs, left
