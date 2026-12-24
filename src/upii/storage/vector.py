import atexit
import errno
import logging
import os
import threading
import time
import uuid

import lancedb
import pyarrow as pa
from typing import List, Optional, Dict, Any
from datetime import datetime, timedelta
from upii.core.config import config
from upii.core.types import Chunk
from upii.core.errors import StorageError

logger = logging.getLogger("upii.vector")

# -- store locks (offline maintenance safety) ---------------------------------
# Every process that opens a store through LocalVectorStore registers as a reader:
# it creates <store>/locks/<random>.lock and holds an exclusive lock on it for its
# lifetime (the OS releases it if the process dies). Offline maintenance (no grace
# period) runs only if it can lock every other file in locks/, i.e. no other process
# has the store open. Files it can lock belong to dead processes and are removed.
#
# <store>/maintenance.lock is held by offline maintenance for its whole run, and
# briefly by a reader while it registers. A reader therefore creates and locks its
# file only while it holds maintenance.lock, so a maintenance scan (which also holds
# it) can never see a reader's file in the window between its creation and its lock,
# and no reader can register between the scan and the end of the cleanup.
# Only exclusive, non-blocking locks are used, so the logic is the same on every OS.

# -- automatic maintenance (T-085) ---------------------------------------------
# Each LanceDB append or delete writes a new table version, and old versions keep
# their data files until maintenance removes them. After every write, LocalVectorStore
# compares the table's version number before and after it; when the write crosses a
# multiple of AUTO_MAINTENANCE_EVERY, grace-mode maintenance runs once, inline. The
# table version is the counter, so short-lived store objects, the CLI, the server and
# the inbox all count together, across processes.
#
# Grace mode only (never offline): versions from the last MAINTENANCE_GRACE stay, so a
# reader on an older version keeps working (T-087). Two catch-ups cover versions a run
# had to keep: in this process, the first write after the grace has passed since a run
# that left versions behind runs it again; and the first write of a process runs it if
# the store already holds more than AUTO_MAINTENANCE_EVERY versions. A failure is logged
# as one warning and never fails the write. Limit: after a burst, a process that stops
# writing keeps that burst's young versions until its next write.

AUTO_MAINTENANCE_EVERY = 100
MAINTENANCE_GRACE = timedelta(minutes=5)
_auto_state: Dict[str, Dict[str, Any]] = {}  # store realpath -> {"checked", "retry_after"}
_auto_lock = threading.Lock()

LOCKS_DIR = "locks"
MAINTENANCE_LOCK = "maintenance.lock"
REGISTER_TIMEOUT_S = 60.0   # how long a reader waits for running offline maintenance
_POLL_S = 0.2
_READ_ONLY_ERRNOS = (errno.EACCES, errno.EPERM, errno.EROFS)

if os.name == "nt":  # pragma: no cover - exercised by the Windows CI job
    import msvcrt

    def _try_lock(fd: int) -> bool:
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False

    def _unlock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
else:
    import fcntl

    def _try_lock(fd: int) -> bool:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return False

    def _unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)


_registry: Dict[str, Optional[Dict[str, Any]]] = {}  # store realpath -> {"fd", "path", "pid"} or None
_registry_guard = threading.Lock()


def _open_rw(path: str) -> int:
    return os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o600)


def _take_maintenance_lock(store: str, timeout: float) -> Optional[int]:
    """Return a locked fd on <store>/maintenance.lock, or None if it stayed held."""
    fd = _open_rw(os.path.join(store, MAINTENANCE_LOCK))
    deadline = time.monotonic() + timeout
    while True:
        if _try_lock(fd):
            return fd
        if time.monotonic() >= deadline:
            os.close(fd)
            return None
        time.sleep(_POLL_S)


def _release(fd: int) -> None:
    try:
        _unlock(fd)
    except OSError:
        pass
    os.close(fd)


def _is_read_only(exc: OSError) -> bool:
    return isinstance(exc, OSError) and exc.errno in _READ_ONLY_ERRNOS


def register_reader(store_path: str) -> None:
    """Register this process as a reader of the store (once per store per process).

    Fails closed: raises StorageError if the lock cannot be taken, so nothing reads the
    store unregistered. One exception: a store folder this process cannot write to is
    opened without a lock (offline maintenance cannot run on it from this account
    either), and a warning is logged."""
    store = os.path.realpath(os.path.abspath(store_path))
    with _registry_guard:
        if store in _registry:
            return
        try:
            os.makedirs(store, exist_ok=True)
        except OSError as exc:
            if not _is_read_only(exc):
                raise StorageError(f"Cannot create the vector store folder {store}: {exc}")
            _registry[store] = None
            logger.warning("Read-only vector store %s: opened without the maintenance lock; "
                           "offline maintenance cannot run on it from this account.", store)
            return
        if not os.access(store, os.W_OK):
            _registry[store] = None
            logger.warning("Read-only vector store %s: opened without the maintenance lock; "
                           "offline maintenance cannot run on it from this account.", store)
            return
        try:
            gate = _take_maintenance_lock(store, REGISTER_TIMEOUT_S)
        except OSError as exc:
            raise StorageError(f"Cannot take the store lock for {store}: {exc}. Not opening the "
                               "store: offline maintenance could delete data this process reads.")
        if gate is None:
            raise StorageError(f"Offline maintenance is running on {store} (waited "
                               f"{REGISTER_TIMEOUT_S:.0f}s). Try again when it has finished.")
        try:
            # Created and locked while we hold maintenance.lock: no scan can see it unlocked.
            locks = os.path.join(store, LOCKS_DIR)
            os.makedirs(locks, exist_ok=True)
            path = os.path.join(locks, uuid.uuid4().hex + ".lock")
            fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
            try:
                locked = _try_lock(fd)
            except OSError:
                locked = False
            if not locked:
                os.close(fd)
                raise OSError(f"could not lock {path}")
        except OSError as exc:
            raise StorageError(f"Cannot take the store lock for {store}: {exc}. Not opening the "
                               "store: offline maintenance could delete data this process reads.")
        finally:
            _release(gate)
        _registry[store] = {"fd": fd, "path": path, "pid": os.getpid()}


def _release_all_store_locks() -> None:
    """Release and remove this process's lock files (process exit; tests). A forked
    child inherits the registry but never removes its parent's files."""
    with _registry_guard:
        for entry in _registry.values():
            if entry and entry["pid"] == os.getpid():
                _release(entry["fd"])
                try:
                    os.remove(entry["path"])
                except OSError:
                    pass
        _registry.clear()


atexit.register(_release_all_store_locks)


def _other_readers(store: str) -> Optional[str]:
    """With maintenance.lock held: None if no other process holds a lock in locks/
    (stale files are removed), else the reason to refuse."""
    own = (_registry.get(store) or {}).get("path")
    locks = os.path.join(store, LOCKS_DIR)
    try:
        names = sorted(os.listdir(locks))
    except FileNotFoundError:
        return None
    except OSError as exc:
        return f"lock_check_failed: {exc}"
    for name in names:
        path = os.path.join(locks, name)
        if not name.endswith(".lock") or path == own:
            continue
        try:
            fd = os.open(path, os.O_RDWR | getattr(os, "O_BINARY", 0))
        except FileNotFoundError:
            continue
        except OSError as exc:
            return f"lock_check_failed: {exc}"
        if not _try_lock(fd):
            os.close(fd)
            return "store_in_use"
        _release(fd)  # nobody holds it: its process is gone
        try:
            os.remove(path)
        except OSError:
            pass
    return None


class LocalVectorStore:
    """Wrapper for LanceDB vector storage."""
    
    def __init__(self):
        register_reader(config.vector_store_path)
        self.db = lancedb.connect(config.vector_store_path)
        self.table_name = "vectors"
        
    def _get_table(self):
        try:
            return self.db.open_table(self.table_name)
        except Exception:
            # Table doesn't exist or other error
            return None

    def add(self, chunks: List[Chunk]) -> None:
        if not chunks:
            return

        # Prepare data
        data = []
        for c in chunks:
            if c.embedding is None:
                continue # Skip chunks without embeddings
            
            data.append({
                "id": c.chunk_hash,
                "vector": c.embedding,
                "text": c.text,
                "doc_id": c.doc_hash,
                "timestamp": datetime.now().isoformat()
            })
            
        if not data:
            return

        try:
            table = self._get_table()
            if table is None:
                # Create
                table = self.db.create_table(self.table_name, data=data)
                before = None
            else:
                before = table.version
                table.add(data)
        except Exception as e:
            raise StorageError(f"LanceDB error: {e}")
        self._after_write(table, before)

    def delete(self, doc_hash: str) -> None:
        """Delete all vectors belonging to a document (by ``doc_id``).

        No-op if the table or rows do not exist. Used by edit/delete handling to
        keep the vector store in sync with the metadata store.
        """
        table = self._get_table()
        if table is None:
            return
        try:
            # Escape single quotes to keep the SQL predicate well-formed.
            safe = doc_hash.replace("'", "''")
            before = table.version
            table.delete(f"doc_id = '{safe}'")
        except Exception as e:
            raise StorageError(f"LanceDB delete error: {e}")
        self._after_write(table, before)

    def delete_chunks(self, chunk_ids: List[str]) -> None:
        """Delete specific vectors by chunk id (``id`` column). No-op if empty."""
        if not chunk_ids:
            return
        table = self._get_table()
        if table is None:
            return
        try:
            quoted = ",".join("'" + c.replace("'", "''") + "'" for c in chunk_ids)
            before = table.version
            table.delete(f"id IN ({quoted})")
        except Exception as e:
            raise StorageError(f"LanceDB delete error: {e}")
        self._after_write(table, before)

    def _after_write(self, table, before: Optional[int]) -> None:
        """Run grace-mode maintenance if this write made it due (see AUTO_MAINTENANCE_EVERY).

        ``before`` is the table version just before the write, or None if the write
        created the table. Never raises: the write has already succeeded.
        """
        try:
            every = AUTO_MAINTENANCE_EVERY
            after = table.version
            key = os.path.realpath(os.path.abspath(config.vector_store_path))
            with _auto_lock:
                state = _auto_state.setdefault(key, {"checked": False, "retry_after": None})
                first, state["checked"] = not state["checked"], True
                retry_after = state["retry_after"]
            due = before is not None and every > 0 and after // every > before // every
            if not due and retry_after is not None and time.monotonic() >= retry_after:
                due = True  # a run had to keep young versions; the grace has passed
            if not due and first and before is not None:
                due = len(table.list_versions()) > every  # versions left by an earlier process
            if due:
                self._auto_maintain(table, key)
        except Exception as exc:  # noqa: BLE001 - the write already succeeded
            logger.warning("Automatic vector store maintenance check failed (%s); the write "
                           "itself succeeded.", type(exc).__name__)

    @staticmethod
    def _auto_maintain(table, key: str) -> None:
        grace = MAINTENANCE_GRACE
        retry = time.monotonic() + grace.total_seconds()
        try:
            table.optimize(cleanup_older_than=grace)
            left = len(table.list_versions())
        except Exception as exc:  # noqa: BLE001 - never fail the write
            # Only the type: LanceDB error text can carry row ids or predicates.
            logger.warning("Automatic vector store maintenance failed (%s); the write itself "
                           "succeeded. It is tried again after the grace period.",
                           type(exc).__name__)
            left = None
        else:
            logger.debug("Automatic vector store maintenance: %d version(s) left", left)
        with _auto_lock:
            _auto_state.setdefault(key, {"checked": True})["retry_after"] = (
                None if left == 1 else retry)

    def search(self, query_vec: List[float], limit: int = 5, where_clause: Optional[str] = None) -> List[Chunk]:
        table = self._get_table()
        if table is None:
            return []
            
        try:
            query = table.search(query_vec).limit(limit)
            if where_clause:
                query = query.where(where_clause)
            
            # to_list() (dicts) rather than to_pandas() so pandas is not a runtime
            # dependency — it is heavy and was never declared, so a clean install
            # would hit "No module named 'pandas'" the first time anyone searched.
            chunks = []
            for row in query.to_list():
                # Reconstruct partial chunk
                chunks.append(Chunk(
                    doc_hash=row['doc_id'],
                    chunk_hash=row['id'],
                    text=row['text'],
                    start_char=0, # Lost in vector store, usually look up in DB if needed
                    end_char=0,
                    embedding=None # Don't return vector
                ))
            return chunks
        except Exception as e:
            raise StorageError(f"LanceDB search error: {e}")
    def chunk_rows(self) -> List[Dict[str, str]]:
        """Every row's ``id``, ``doc_id`` and ``text`` (never the vectors), for repair."""
        table = self._get_table()
        if table is None:
            return []
        try:
            t = table.search().select(["id", "doc_id", "text"]).limit(None).to_arrow()
        except Exception as e:
            raise StorageError(f"LanceDB read error: {e}")
        return [{"id": i, "doc_id": d, "text": x} for i, d, x in
                zip(t.column("id").to_pylist(), t.column("doc_id").to_pylist(),
                    t.column("text").to_pylist())]

    def search_scored(
        self, query_vec: List[float], limit: int = 5, where_clause: Optional[str] = None,
        distinct: bool = True,
    ) -> List[Dict[str, Any]]:
        """Like :meth:`search` but keeps the similarity distance and timestamp.

        Returns a list of ``{"chunk": Chunk, "distance": float, "timestamp": str}``
        ordered by ascending distance (most similar first). ``distance`` is the raw
        LanceDB metric (L2 by default); the caller converts it to a similarity. The
        rehydrator needs the distance for the *semantic* signal and the ingest
        timestamp for the *temporal* recency signal, both of which the plain
        :meth:`search` discards.

        ``distinct=True`` (the default) returns up to ``limit`` *different* chunk ids. A chunk held by
        many documents has one row per document, and those copies would otherwise fill
        the whole result. Ids already returned are excluded from the next query
        (``id NOT IN (...)``, applied before the vector search), so each extra query
        adds at least one new id or finds the store exhausted: at most ``limit`` queries,
        usually one. All copies of an id that came back are returned, so the caller sees
        every document the result came from. ``distinct=False`` returns the raw rows.
        """
        table = self._get_table()
        if table is None:
            return []
        try:
            if not distinct:
                return [self._scored(r) for r in self._query(table, query_vec, limit, where_clause)]
            out: List[Dict[str, Any]] = []
            seen: List[str] = []
            while len(seen) < limit:
                want = limit - len(seen)
                where = where_clause
                if seen:
                    quoted = ",".join("'" + c.replace("'", "''") + "'" for c in seen)
                    excl = f"id NOT IN ({quoted})"
                    where = f"({where_clause}) AND {excl}" if where_clause else excl
                rows = self._query(table, query_vec, want, where, prefilter=True)
                new_ids = list(dict.fromkeys(r["id"] for r in rows if r["id"] not in seen))
                out.extend(self._scored(r) for r in rows if r["id"] in new_ids)
                seen.extend(new_ids)
                if len(rows) < want or not new_ids:
                    break  # no more rows for this query
            return out
        except Exception as e:
            raise StorageError(f"LanceDB search error: {e}")

    @staticmethod
    def _query(table, query_vec, limit, where, prefilter=False) -> List[Dict[str, Any]]:
        query = table.search(query_vec).limit(limit)
        if where:
            query = query.where(where, prefilter=True) if prefilter else query.where(where)
        return query.to_list()  # dicts, no pandas dependency

    @staticmethod
    def _scored(row) -> Dict[str, Any]:
        dist = row.get("_distance")
        return {
            "chunk": Chunk(
                doc_hash=row["doc_id"],
                chunk_hash=row["id"],
                text=row["text"],
                start_char=0,
                end_char=0,
                embedding=None,
            ),
            "distance": float(dist) if dist is not None else None,
            "timestamp": row.get("timestamp"),
        }

    def count(self) -> int:
        table = self._get_table()
        if table is None:
            return 0
        return len(table)

    def get_stats(self) -> Dict[str, Any]:
        table = self._get_table()
        if table is None:
            return {"count": 0, "last_ingest": None}
        
        # LanceDB specific way to get last modified or max timestamp?
        # For simplicity in v0.5, we rely on count. Timestamp query might be slow.
        return {
            "count": len(table)
        }

    def run_maintenance(self, offline: bool = False) -> Dict[str, Any]:
        """Run LanceDB table maintenance (compaction + old-version cleanup).

        Removes dataset versions older than the current timestamp and compacts
        small data files so that disk usage stays proportional to active data.

        Args:
            offline: When True, clears all old versions immediately
                (``cleanup_older_than=timedelta(0)``). Use only for offline/batch
                runs where no concurrent readers exist. Default: a 5-minute grace
                period protects in-progress reads.

        offline=True runs only when no other process has this store open through
        LocalVectorStore (``upii serve``, the MCP server, the overlay, the watcher, the
        CLI): it holds <store>/maintenance.lock and must be able to lock every other
        reader's file in <store>/locks/. Otherwise it changes nothing and returns
        error ``"store_in_use"`` (another reader), ``"maintenance_running"`` (another
        offline run), ``"store_read_only"`` (the store folder is not writable for this
        account, so readers open it without a lock) or ``"lock_check_failed: ..."``. Readers in this same process are
        not detected: run offline maintenance from its own batch process.

        Returns ``{"versions_before": int, "versions_after": int, "error": str | None}``.
        """
        if not offline:
            return self._optimize(MAINTENANCE_GRACE)

        store = os.path.realpath(os.path.abspath(config.vector_store_path))
        if os.path.isdir(store) and not os.access(store, os.W_OK):
            # The same test register_reader uses to open a store without a lock: a reader
            # may have it open unregistered, so it is never cleaned from this account.
            return self._refused("store_read_only", store)
        try:
            gate = _take_maintenance_lock(store, 0)
        except OSError as exc:
            return self._refused(f"lock_check_failed: {exc}", store)
        if gate is None:
            return self._refused("maintenance_running", store)
        try:
            reason = _other_readers(store)
            if reason:
                return self._refused(reason, store)
            return self._optimize(timedelta(seconds=0))
        finally:
            _release(gate)

    @staticmethod
    def _refused(reason: str, store: str) -> Dict[str, Any]:
        logger.warning("Offline vector maintenance refused for %s (%s): another process may be "
                       "reading this store. Stop it, or run maintenance without offline mode.",
                       store, reason)
        return {"versions_before": 0, "versions_after": 0, "error": reason}

    def _optimize(self, grace: timedelta) -> Dict[str, Any]:
        table = self._get_table()
        if table is None:
            return {"versions_before": 0, "versions_after": 0, "error": None}

        try:
            versions_before = table.list_versions().__len__()
            table.optimize(cleanup_older_than=grace)
            versions_after = table.list_versions().__len__()
            return {
                "versions_before": versions_before,
                "versions_after": versions_after,
                "error": None,
            }
        except Exception as exc:
            logger.error("LanceDB maintenance failed: %s", exc)
            return {
                "versions_before": 0,
                "versions_after": 0,
                "error": str(exc),
            }
