"""`upii doctor` health-check helpers — a clean-machine check that never downloads
or imports sentence-transformers / huggingface_hub / torch.
"""

import os
import secrets
import shutil
import sqlite3
import logging
from typing import Dict, Any

import ollama
from upii.analysis.model_cache import model_is_cached as _model_is_cached  # noqa: F401
from upii.core.config import config
from upii.storage.db import DB
from upii.storage.vector import LocalVectorStore

logger = logging.getLogger(__name__)

# --------------------------------------------------------------------------- #
# remediation hints                                                           #
# --------------------------------------------------------------------------- #

_HINTS: dict[str, str] = {
    "sqlite": (
        "Move the damaged database file aside, then re-run "
        "`upii ingest <folder>`. Check the file's permissions."
    ),
    "vector_db": (
        "Move the vectors folder aside, then re-run "
        "`upii ingest <folder>` to rebuild it."
    ),
    "disk": "Free space on the drive that holds the memory folder.",
    "model": (
        "Start Ollama (`ollama serve`), or install it from ollama.com. "
        "Until then `upii ask` gives no answer; `--no-answer` still shows the passages."
    ),
    "embedding": (
        "Online, with HF_HUB_OFFLINE unset, run `upii ingest <folder>` once. "
        "The model is then cached and later runs work offline."
    ),
    "ingestion": "Run `upii ingest <folder>` to add your first documents.",
    "staging": (
        "Review or approve pending inbox events before running doctor again."
    ),
}


def remediation(name: str, result: str) -> str:
    """Return a one-line fix hint for a WARN or FAIL check."""
    if name == "sqlite":
        return _HINTS["sqlite"]
    if name == "vector_db":
        return _HINTS["vector_db"]
    if name == "disk":
        return _HINTS["disk"]
    if name == "model":
        if "remote" in result.lower() or "gemini" in result.lower():
            return "Check llm_provider and GEMINI_API_KEY, or set llm_provider: local."
        if "connection error" in result.lower() or "ollama offline" in result.lower():
            return _HINTS["model"]
        return f"Run `ollama pull {config.llm_model}`, or set llm_model in .upii_config.yaml."
    if name == "embedding":
        return _HINTS["embedding"]
    if name == "ingestion":
        return _HINTS["ingestion"]
    if name == "staging":
        return _HINTS["staging"]
    return ""


class Doctor:
    """System health checks.

    ``redact=False`` (``upii doctor``, local terminal) keeps the full text of each
    failure. ``redact=True`` (the HTTP API's /health) returns a fixed message plus
    "(ref: <8 hex>)" on every failure path instead, and logs the exception locally with
    logger.exception and the same ref: no exception text, path or hostname in the reply.
    """

    def __init__(self, redact: bool = False) -> None:
        self.redact = redact

    def _failed(self, check: str, level: str, full: str, fixed: str) -> str:
        """Call from inside an ``except`` block."""
        if not self.redact:
            return full
        ref = secrets.token_hex(4)
        logger.exception("Health check %s: %s (ref: %s)", check, level, ref)
        return f"{level}: {fixed} (ref: {ref})"

    def check_all(self) -> Dict[str, Any]:
        """Run every health check and return a dict keyed by check name."""
        return {
            "sqlite": self.check_sqlite(),
            "vector_db": self.check_vector_db(),
            "disk": self.check_disk(),
            "model": self.check_model(),
            "embedding": self.check_embedding(),
            "ingestion": self.check_last_ingestion(),
            "staging": self.check_staging(),
        }

    def check_sqlite(self) -> str:
        """Verify the SQLite database at :data:`config.db_path` is readable and not corrupt."""
        try:
            # An empty memory is a valid state: the DB is created on first ingest.
            # Checked before connecting, since sqlite3.connect would create the file.
            if not os.path.exists(config.db_path):
                return "READY: empty memory, created on first ingest"
            db = DB()
            conn = db.get_connection()
            try:
                # SELECT 1 never touches the file; reading the schema forces SQLite
                # to parse the header, so a corrupt file fails here.
                conn.execute("PRAGMA schema_version").fetchone()
            finally:
                conn.close()
            return "OK"
        except sqlite3.DatabaseError as e:
            return self._failed("sqlite", "FAIL",
                                f"FAIL: database is unreadable or corrupt ({config.db_path}): {e}",
                                "database is unreadable or corrupt")
        except Exception as e:
            return self._failed("sqlite", "FAIL", f"FAIL: {e}", "database check failed")

    def check_vector_db(self) -> str:
        """Verify the LanceDB vector store at :data:`config.vector_store_path` is accessible."""
        try:
            if not os.path.exists(config.vector_store_path):
                return "READY: no vectors yet, created on first ingest"
            vs = LocalVectorStore()
            count = vs.count()
            return f"OK ({count} vectors)"
        except Exception as e:
            return self._failed("vector_db", "FAIL", f"FAIL: {e}", "vector store check failed")

    def check_disk(self) -> str:
        """Check free disk space on the partition holding the working directory."""
        try:
            # Check current directory partition
            total, used, free = shutil.disk_usage(".")
            free_gb = free // (2**30)
            if free_gb < 1:
                return f"WARN: Low disk space ({free_gb} GB free)"
            return f"OK ({free_gb} GB free)"
        except Exception as e:
            return self._failed("disk", "FAIL", f"FAIL: {e}", "disk check failed")

    def check_model(self) -> str:
        """Verify Ollama connectivity and that :data:`config.llm_model` is available."""
        try:
            # LocalLLM probes Ollama when it is created
            from upii.analysis.llm import LocalLLM
            from upii.core.errors import ModelError
            try:
                llm = LocalLLM()
            except ModelError as e:
                return self._failed("model", "FAIL", f"FAIL: {e}",
                                    "answer model is not configured correctly")
            if llm.use_gemini:
                if self.redact:
                    return f"OK (remote: {llm.gemini_model})"
                return f"OK (remote: {llm.gemini_model}, llm_provider=remote)"
            if llm.is_mock:
                return "WARN: Ollama offline (no answer model)"

            # Verify we can talk to Ollama.
            # Older ollama clients return a plain dict with 'models' -> [{'name': ...}].
            # Newer clients (>=0.4) return a Pydantic ListResponse with .models -> [Model(model='...')].
            resp = ollama.list()
            raw_models = getattr(resp, "models", None)
            if raw_models is None and isinstance(resp, dict):
                raw_models = resp.get("models", [])
            raw_models = raw_models or []

            model_names = []
            for m in raw_models:
                name = getattr(m, "model", None) or getattr(m, "name", None)
                if name is None and isinstance(m, dict):
                    name = m.get("model") or m.get("name")
                if name:
                    model_names.append(name)

            # config.llm_model might be "llama3.2" or "llama3.2:latest"
            # We do a loose check
            if any(config.llm_model in m for m in model_names):
                return f"OK (Found {config.llm_model})"

            full = f"WARN: Model {config.llm_model} not found in Ollama list: {model_names}"
            if not self.redact:
                return full
            # No exception here: the model list goes to the log, not the reply.
            ref = secrets.token_hex(4)
            logger.warning("Health check model: WARN, %s (ref: %s)", full[len("WARN: "):], ref)
            return f"WARN: the configured model is not in Ollama's model list (ref: {ref})"
        except Exception as e:
            return self._failed("model", "FAIL", f"FAIL: Ollama connection error: {e}",
                                "Ollama connection error")

    def check_embedding(self) -> str:
        """Embedding model readiness. Never downloads or imports transformers."""
        model_name = getattr(config, "embedding_model", "all-MiniLM-L6-v2")
        if _model_is_cached(model_name):
            return "OK"
        return f"WARN: embedding model {model_name} is not cached; the first ingest downloads it (needs internet)"

    def check_last_ingestion(self) -> str:
        """Return the timestamp of the most recent successful ingestion run."""
        try:
            # Doctor must never create files; DB() would create an empty upii.db.
            if not os.path.exists(config.db_path):
                return "READY: nothing ingested yet"
            db = DB()
            conn = db.get_connection()
            cur = conn.cursor()
            cur.execute("SELECT MAX(ingestion_time) FROM documents")
            last = cur.fetchone()[0]
            conn.close()
            if not last:
                return "WARN: No documents ingested yet"
            return f"OK (Last: {last})"
        except Exception as e:
            return self._failed("ingestion", "FAIL", f"FAIL: {e}", "ingestion check failed")

    def check_staging(self) -> str:
        """Read-only integrity check for orphaned inbox events.

        Flags pending non-delete events in *inbox_events* that have no
        matching row in *staging_docs* (staged content may be missing).
        Delete events are intentionally excluded because they carry no content.
        """
        path = config.staging_db_path
        if not os.path.exists(path):
            return "READY: no staging database"

        try:
            # Read-only open to avoid any file mutation.
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            cur = conn.cursor()

            # Pending non-delete events lacking a staging_docs row.
            orphans = cur.execute(
                """SELECT e.event_id, e.file_path, e.event_type
                   FROM events e
                       LEFT JOIN staging_docs sd ON sd.source_event_id = e.event_id
                  WHERE e.status = 'pending'
                    AND e.event_type != 'deleted'
                    AND sd.staging_id IS NULL"""
            ).fetchall()

            conn.close()
        except sqlite3.OperationalError as e:
            # May be corrupt or incompatible format.
            return self._failed("staging", "FAIL", f"FAIL: staging database unreadable ({path}): {e}",
                                "staging database unreadable")

        if not orphans:
            return "OK"

        ids = ", ".join(o[0] for o in orphans)
        paths_list = ", ".join(o[1] for o in orphans)
        full = (
            f"WARN: orphaned pending events ({len(orphans)}): "
            f"{ids}; files may be missing staged content [{paths_list}]"
        )
        if not self.redact:
            return full
        # No exception here: the event ids and file paths go to the log, not the reply.
        ref = secrets.token_hex(4)
        logger.warning("Health check staging: %s (ref: %s)", full, ref)
        return (f"WARN: orphaned pending events ({len(orphans)}); files may be missing "
                f"staged content (ref: {ref})")
