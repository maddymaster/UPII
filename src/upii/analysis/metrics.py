"""Local-only usage-metrics collector.

Latency samples, error counts and daily counters are persisted in SQLite; nothing
leaves the device.  :meth:`export_anonymized` returns an anonymised summary.
"""

import datetime
import math
import os
import re
import sqlite3
import threading
from typing import Any, Dict, List, Optional

from upii.core.config import config
from upii.core.logger import logger
from upii.storage.db import DB

# A latency action or error category must be a short lowercase token: letters,
# digits, "_", "." or "-", starting with a letter or digit, at most 32 characters.
# Anything else (paths, emails, URLs, chunk ids, free text) is dropped, because
# labels become keys in the anonymised export. Callers should pass constants
# such as "search" or "model_timeout", never user data: a token like "john.doe"
# still fits the pattern.
_LABEL_RE = re.compile(r"[a-z0-9][a-z0-9_.-]{0,31}")

_CREATE_TABLES = (
    """
    CREATE TABLE IF NOT EXISTS metrics_latency (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        action TEXT NOT NULL,
        ms REAL NOT NULL,
        created_at TEXT NOT NULL DEFAULT (datetime('now'))
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS metrics_errors (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        category TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT (datetime('now'))
    )
    """,
)


class MetricsCollector:
    """
    Collects local-only usage metrics (telemetry). Nothing leaves the device.

    Daily counters live in the 'daily_metrics' table in upii.db. Latency samples
    and error counts live in 'metrics_latency' and 'metrics_errors' in the same
    file, created on the first write, so an export from a fresh process includes
    earlier runs. Reading never creates upii.db.
    """
    _instance = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super(MetricsCollector, cls).__new__(cls)
            cls._instance.db = DB()
            cls._instance._lock = threading.Lock()  # serialises latency/error writes
        return cls._instance

    def _db_exists(self) -> bool:
        return os.path.exists(self.db.path)

    @staticmethod
    def _valid_label(label: Any, kind: str) -> Optional[str]:
        """Return *label* if it is an allowed token, else None.

        The rejected text is never logged: it may be the very path or email
        the allowlist exists to keep out.
        """
        if isinstance(label, str) and _LABEL_RE.fullmatch(label):
            return label
        logger.warning(f"Metrics: dropped a sample with an invalid {kind} label "
                       "(allowed: up to 32 of a-z 0-9 _ . -)")
        return None

    def _get_today_date(self) -> str:
        return datetime.date.today().isoformat()

    def _upsert_counter(self, column: str, increment: int = 1):
        """Generic upsert for counter columns."""
        today = self._get_today_date()
        conn = self.db.get_connection()
        try:
            cursor = conn.cursor()
            # Upsert: Try insert, if exists, update
            cursor.execute(
                f"""
                INSERT INTO daily_metrics (date, {column}) VALUES (?, ?)
                ON CONFLICT(date) DO UPDATE SET {column} = {column} + ?
                """,
                (today, increment, increment)
            )
            conn.commit()
        except Exception as e:
            logger.error(f"Failed to update metrics: {e}")
        finally:
            conn.close()

    def track_query(self):
        """Record a user query."""
        self._upsert_counter("queries_count", 1)

    def track_explicit_ingest(self, count: int = 1):
        """Record explicit ingestion (CLI)."""
        self._upsert_counter("explicit_ingest_count", count)

    def track_passive_ingest(self, count: int = 1):
        """Record passive ingestion (Inbox promotion)."""
        self._upsert_counter("passive_ingest_count", count)

    def update_db_snapshot(self):
        """Snapshot DB size and doc count."""
        today = self._get_today_date()
        db_path = config.db_path
        size_mb = 0.0
        if os.path.exists(db_path):
            size_mb = os.path.getsize(db_path) / (1024 * 1024)

        conn = self.db.get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT COUNT(*) FROM documents")
            doc_count = cursor.fetchone()[0]

            cursor.execute(
                """
                INSERT INTO daily_metrics (date, total_docs_count, db_size_mb) VALUES (?, ?, ?)
                ON CONFLICT(date) DO UPDATE SET
                   total_docs_count = excluded.total_docs_count,
                   db_size_mb = excluded.db_size_mb
                """,
                (today, doc_count, size_mb)
            )
            conn.commit()
        except Exception as e:
            logger.error(f"Failed to snapshot metrics: {e}")
        finally:
            conn.close()

    def log_mcp_call(self, tool: str, query: Optional[str], chunk_ids: list) -> None:
        """Record one MCP tool call to the local egress audit log (best-effort)."""
        try:
            self.db.log_mcp_call(tool, query, chunk_ids or [])
        except Exception as e:
            logger.error(f"Failed to log MCP call: {e}")

    def get_mcp_calls(self, limit: int = 50) -> list[Dict[str, Any]]:
        """Recent MCP tool calls (newest first) for transparency; [] with no upii.db."""
        if not self._db_exists():
            return []
        try:
            return self.db.get_mcp_call_log(limit=limit)
        except Exception:
            return []

    def get_history(self, limit: Optional[int] = 7) -> list[Dict[str, Any]]:
        """Daily counter rows, newest first.

        ``limit=None`` returns every row; ``limit=0`` returns none (SQL LIMIT 0).
        With no upii.db or no daily_metrics table yet, returns [] and creates nothing.
        """
        if not self._db_exists():
            return []
        conn = self.db.get_connection()
        conn.row_factory = sqlite3.Row
        try:
            cursor = conn.cursor()
            if limit is None:
                cursor.execute("SELECT * FROM daily_metrics ORDER BY date DESC")
            else:
                cursor.execute("SELECT * FROM daily_metrics ORDER BY date DESC LIMIT ?", (limit,))
            return [dict(row) for row in cursor.fetchall()]
        except sqlite3.OperationalError:
            return []  # no daily_metrics table yet
        finally:
            conn.close()

    # ---- Latency and errors (persisted, created on first write) ----

    def _insert(self, sql: str, params: tuple, what: str) -> None:
        with self._lock:
            conn = None
            try:
                conn = self.db.get_connection()
                for stmt in _CREATE_TABLES:
                    conn.execute(stmt)
                conn.execute(sql, params)
                conn.commit()
            except Exception as e:
                logger.error(f"Failed to persist {what}: {type(e).__name__}")
            finally:
                if conn is not None:
                    conn.close()

    def _select(self, sql: str) -> List[tuple]:
        """Rows from a metrics table; [] when upii.db or the table does not exist."""
        if not self._db_exists():
            return []
        conn = None
        try:
            conn = self.db.get_connection()
            return conn.execute(sql).fetchall()
        except sqlite3.Error:
            return []
        finally:
            if conn is not None:
                conn.close()

    def track_latency(self, action: str, ms: float) -> None:
        """Record one latency sample for *action*, in milliseconds (rounded to 0.1).

        Dropped with a warning: an *action* that is not an allowed token, and an
        *ms* that is not a finite, non-negative number (NaN, inf, negative, bool,
        string).
        """
        valid = self._valid_label(action, "action")
        if valid is None:
            return
        if isinstance(ms, bool) or not isinstance(ms, (int, float)) or not math.isfinite(ms) or ms < 0:
            logger.warning("Metrics: dropped a latency sample that is not a finite, non-negative number")
            return
        self._insert("INSERT INTO metrics_latency (action, ms) VALUES (?, ?)",
                     (valid, round(float(ms), 1)), "latency sample")

    def track_error(self, category: str = "default") -> None:
        """Record one error under *category*; dropped with a warning if it is not an allowed token."""
        valid = self._valid_label(category, "category")
        if valid is None:
            return
        self._insert("INSERT INTO metrics_errors (category) VALUES (?)", (valid,), "error")

    def _percentile(self, samples: List[float], p: float) -> float:
        """The *p*-th percentile (0-100) of *samples*, linearly interpolated; 0.0 when empty.

        Raises ValueError if *p* is not a number between 0 and 100 inclusive.
        """
        if not (0 <= p <= 100):  # also false for NaN
            raise ValueError(f"percentile p must be 0 <= p <= 100, got {p}")
        if not samples:
            return 0.0
        s = sorted(samples)
        k = (len(s) - 1) * (p / 100.0)
        f = int(math.floor(k))
        c = min(f + 1, len(s) - 1)
        if f == c:
            return s[f]
        return s[f] + (k - f) * (s[c] - s[f])

    # ---- Anonymised export (no paths, content, or PII) ----

    def export_anonymized(self) -> Dict[str, Any]:
        """Return an anonymised summary: ``{"daily": [...], "latency": {...}, "errors": {...}}``.

        * daily: one row per day with numeric counters only (date, queries,
          explicit_ingest, passive_ingest, total_docs, db_size_mb).
        * latency: per action, ``{p50, p95, count}`` over the persisted samples.
        * errors: per category, the persisted error count.

        Action and category keys are allowlisted tokens (see ``_LABEL_RE``). No file
        paths, query text, chunk ids, email addresses or content are read into it.
        With no upii.db, every part is empty and no file is created.
        """
        daily: List[Dict[str, Any]] = []
        for r in self.get_history(limit=None):
            daily.append({
                "date": r.get("date") or "",
                "queries": r.get("queries_count") or 0,
                "explicit_ingest": r.get("explicit_ingest_count") or 0,
                "passive_ingest": r.get("passive_ingest_count") or 0,
                "total_docs": r.get("total_docs_count") or 0,
                "db_size_mb": round(float(r.get("db_size_mb") or 0.0), 2),
            })

        groups: Dict[str, List[float]] = {}
        for action, ms in self._select("SELECT action, ms FROM metrics_latency ORDER BY id"):
            groups.setdefault(action, []).append(ms)
        latency = {
            action: {
                "p50": round(self._percentile(samples, 50), 1),
                "p95": round(self._percentile(samples, 95), 1),
                "count": len(samples),
            }
            for action, samples in groups.items()
        }

        errors = {category: count for category, count in self._select(
            "SELECT category, COUNT(*) FROM metrics_errors GROUP BY category ORDER BY category")}

        return {"daily": daily, "latency": latency, "errors": errors}
