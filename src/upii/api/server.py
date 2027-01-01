"""Local HTTP API over UPII's retrieval stack, so a web app can use it without the CLI.

Everything runs in-process against the same code paths as the CLI: the shared
ingestion pipeline, the fusion rehydrator (via ``SearchEngine``), ``LocalLLM`` and the
approval inbox (``upii.ambient.inbox``). Nothing shells out.

Sovereignty and safety defaults:

- binds to 127.0.0.1 (see ``upii serve``) and answers only requests whose Host header
  is loopback, which blocks DNS-rebinding pages from reaching the API through the
  browser; extra hosts come from ``UPII_ALLOWED_HOSTS``;
- ``UPII_API_KEY`` set -> every request must carry it in ``X-API-Key``;
- CORS is off unless ``UPII_ALLOWED_ORIGINS`` lists origins;
- /ask answers locally by default (``local_only: true``) and returns 503 rather than
  falling back to a cloud model or a made-up reply; a remote model is reachable only when the
  client sends ``local_only: false`` AND the server's ``llm_provider`` is ``remote``
  (a GEMINI_API_KEY alone never switches to remote);
- every request is appended to the existing audit trail (``audit_logs`` in
  staging.db, source ``api``) with the endpoint, status and a SHA-256 of the query,
  never the query, document text or key.

Errors always have the shape ``{"error": "<code>", "detail": "<message>"}``.
"""
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import threading
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from fastapi import Depends, FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError, ResponseValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException

from upii import __version__
from upii.core.config import config

logger = logging.getLogger("upii.api")

LOOPBACK_HOSTS = ["127.0.0.1", "localhost", "::1", "[::1]"]
_STATUS_RE = re.compile(r"^\s*(READY|OK|WARN|FAIL)\b[:\s]*(.*)$", re.DOTALL)
_HTTP_ERROR_CODES = {400: "bad_request", 401: "unauthorized", 403: "forbidden",
                     404: "not_found", 405: "method_not_allowed", 409: "conflict"}
_HTTP_ERROR_MESSAGES = {400: "Bad request.", 401: "Unauthorized.", 403: "Forbidden.",
                        404: "Not found.", 405: "Method not allowed.", 409: "Conflict."}


def error_ref() -> str:
    """A short id that ties an error response to its log line: 8 hex characters."""
    return secrets.token_hex(4)


def with_ref(message: str, ref: str) -> str:
    return f"{message} (ref: {ref})"


class APIError(Exception):
    """Raised by handlers; rendered as ``{"error": code, "detail": detail}``.

    ``message`` must be fixed text: never exception text, a path or a hostname. The
    detail is the message plus "(ref: <8 hex>)"; the handler logs the exception (and,
    when raised ``from`` another exception, its cause) with the same ref.
    """

    def __init__(self, status_code: int, error: str, message: str):
        self.status_code, self.error = status_code, error
        self.ref = error_ref()
        self.detail = with_ref(message, self.ref)


# -- request bodies -----------------------------------------------------------
class IngestRequest(BaseModel):
    path: str = Field(..., min_length=1)
    recursive: bool = True
    background: bool = False


class SearchRequest(BaseModel):
    query: str = Field(..., min_length=1)
    limit: int = Field(10, ge=1, le=100)


class AskRequest(BaseModel):
    question: str = Field(..., min_length=1)
    no_answer: bool = False
    local_only: bool = True
    debug: bool = False
    min_similarity: Optional[float] = Field(None, ge=0.0, le=1.0)


# -- response bodies ----------------------------------------------------------
# One model per success body, matching what each handler returns. Routes use
# response_model_exclude_unset=True, so a key a handler leaves out stays out of
# the body; a field with a default below is one that is only sometimes present.
# Unknown keys are refused (extra="forbid"): a handler that adds a key without
# updating its model fails loudly instead of the key being dropped silently.
class _Response(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ErrorBody(_Response):
    """Every error body. Declared in the contract for 422 only (for now)."""
    error: str = Field(..., description="validation_error, or no_supported_files on /ingest")
    detail: str = Field(..., description="Human-readable reason")


# Our handlers turn every 422 into ErrorBody; declaring it here also stops FastAPI
# from describing these 422s as its own HTTPValidationError.
VALIDATION_422 = {422: {"model": ErrorBody,
                        "description": "The request failed validation (or, on /ingest, "
                                       "no supported files were found)"}}

# Generic error declaration using the same ErrorBody for all non-200/422 codes.
_ERROR_BODY = {"model": ErrorBody, "description": ""}


class Check(_Response):
    status: str = Field(..., description="OK, READY, WARN or FAIL")
    detail: str


class LocalModel(_Response):
    provider: str
    name: str
    status: Optional[str]


class RemoteModel(_Response):
    provider: str
    name: str
    key_configured: bool
    enabled: bool


class AnswerModel(_Response):
    default: str
    configured_provider: str
    local: LocalModel
    remote: RemoteModel


class HealthResponse(_Response):
    status: str
    version: str
    instance: Optional[str]
    checks: Dict[str, Check]
    answer_model: AnswerModel


class IngestFile(_Response):
    path: str
    status: str = Field(..., description="ingested, updated, skipped or error")
    document_hash: Optional[str]
    chunks: int
    removed_chunks: Optional[int] = Field(None, description="Only when status is updated")
    error: Optional[str] = Field(None, description="Only when status is error")


class IngestSummary(_Response):
    ingested: int
    updated: int
    skipped: int
    error: int


class IngestResponse(_Response):
    path: str
    recursive: bool
    summary: IngestSummary
    files: List[IngestFile]


class IngestAccepted(_Response):
    job_id: str
    status: str
    status_url: str


class JobProgress(_Response):
    processed: int


class JobError(_Response):
    error: str
    detail: str


class IngestJob(_Response):
    job_id: str
    status: str = Field(..., description="running, done or failed")
    path: str
    recursive: bool
    progress: JobProgress
    started_at: str
    result: Optional[IngestResponse] = Field(None, description="Only when status is done")
    error: Optional[JobError] = Field(None, description="Only when status is failed")
    finished_at: Optional[str] = Field(None, description="Only when the job has finished")


class InboxItem(_Response):
    id: str
    path: str
    type: str
    hash: Optional[str]
    time: Optional[str]
    status: str


class InboxResponse(_Response):
    items: List[InboxItem]


class ApproveResponse(_Response):
    id: str
    outcome: str
    in_memory: bool
    path: str
    document_hash: Optional[str]
    chunks: int


class RejectResponse(_Response):
    id: str
    outcome: str
    path: str


class Scores(_Response):
    semantic: float
    temporal: float
    relational: float
    fused: float


class SearchResult(_Response):
    rank: int
    text: str
    document_path: Optional[str]
    document_hash: Optional[str]
    doc_id: str
    chunk_hash: str
    scores: Scores


class SearchResponse(_Response):
    weights: Dict[str, float]
    results: List[SearchResult]


class AskSource(_Response):
    rank: int
    document_path: Optional[str]
    document_hash: Optional[str]
    chunk_hash: str
    passage: str
    scores: Optional[Scores] = Field(None, description="Only with debug=true")
    similarity: Optional[float] = Field(None, description="Only with debug=true")


class ModelInfo(_Response):
    name: str
    provider: str
    location: str


class Usage(_Response):
    """Counts, latency and model name of the model call(s); never prompt or answer text."""
    input_tokens: int
    output_tokens: int
    latency_ms: int
    model: str
    estimated: bool


class SentenceVerificationModel(_Response):
    text: str
    cited: List[int]
    supported: bool
    overlap: float
    quoted_spans_ok: bool
    reason: str


class VerificationModel(_Response):
    verified: bool
    citation_validity: float
    groundedness_score: float
    cited_count: int
    stripped_citations: List[int]
    ungrounded_count: int
    uncited_count: int
    sentences: List[SentenceVerificationModel]


class AskResponse(_Response):
    answer: Optional[str]
    found: bool
    model: Optional[ModelInfo]
    sources: List[AskSource]
    usage: Optional[Usage]
    verification: Optional[VerificationModel] = None
    detail: Optional[str] = Field(None, description="Only when no passage reached rag_min_similarity")


class SourceDocument(_Response):
    path: str
    document_hash: str
    source_type: str
    ingestion_time: Optional[str]


class SourcesResponse(_Response):
    documents: List[SourceDocument]


class AuditEntry(_Response):
    id: str
    timestamp: Optional[str]
    source: str
    action: str
    # Any JSON value: the row's stored details as-is (normally an object, but a
    # stored null, list or string is returned unchanged, as before the models).
    details: Any


class AuditResponse(_Response):
    limit: int
    offset: int
    entries: List[AuditEntry]


# -- helpers ------------------------------------------------------------------
def _env_list(name: str) -> List[str]:
    return [v.strip() for v in os.environ.get(name, "").split(",") if v.strip()]


def is_loopback_host(name: str) -> bool:
    """True for ``localhost`` and loopback IP literals (127.0.0.0/8, ::1), with or
    without brackets or a trailing dot. ``0.0.0.0``, ``::`` and every other name are not."""
    host = (name or "").strip().strip("[]").rstrip(".").lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def env_allowed_hosts() -> List[str]:
    return _env_list("UPII_ALLOWED_HOSTS")


def _shown_model(request: Request, info: Dict[str, str]) -> Dict[str, str]:
    """The /ask ``model`` object as this caller may see it: the Ollama host in
    ``remote(<url>)`` only for a loopback caller. The caller is the TCP peer, never the
    Host header, which the client sets."""
    location = str(info.get("location", ""))
    client = request.client
    if location.startswith("remote(") and not (client and is_loopback_host(client.host)):
        return dict(info, location="remote")
    return info


WATCHER_SOURCE = "filesystem"
WATCHER_ERROR_TEXT = "Watcher scan failed."
_WATCHER_ERROR_RE = re.compile(r"^Watcher scan failed\. \(ref: [0-9a-f]{8}\)$")


# -- audit query HMAC -----------------------------------------------------------
# The audit trail records which question or path a call carried as an HMAC-SHA256
# keyed per install, so short or guessable questions cannot be confirmed by hashing
# guesses. The key is 32 random bytes beside .upii_serve.json in the memory folder,
# created on first use with mode 0600. Rows written before keep their plain
# query_sha256: they are not rewritten.
AUDIT_KEY_FILE = ".upii_audit_key"
_AUDIT_KEY_BYTES = 32


class _AuditKey:
    """The memory folder is the working directory at the first hashed request, and the
    path is fixed from then on. `upii serve` changes into the folder (use_data_dir)
    before create_app, so this is where it writes .upii_serve.json; resolving it late
    also follows callers that build the app first and change folder afterwards."""

    def __init__(self, folder: Optional[str] = None):
        self.path = os.path.join(folder, AUDIT_KEY_FILE) if folder else None
        self._key: Optional[bytes] = None
        self._lock = threading.Lock()
        self._warned = False

    def get(self) -> Optional[bytes]:
        if self._key is not None:
            return self._key
        with self._lock:
            if self._key is None:
                if self.path is None:
                    self.path = os.path.join(os.getcwd(), AUDIT_KEY_FILE)
                self._key = self._load_or_create()
                if self._key is None and not self._warned:
                    self._warned = True
                    logger.warning("Audit key unavailable; audit rows carry no query hash")
            return self._key

    def _load_or_create(self) -> Optional[bytes]:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        try:
            fd = os.open(self.path, flags, 0o600)
        except FileExistsError:
            return self._read()
        except OSError:
            return None
        key = secrets.token_bytes(_AUDIT_KEY_BYTES)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(key)
                fh.flush()
                os.fsync(fh.fileno())
        except OSError:
            try:
                os.unlink(self.path)
            except OSError:
                pass
            return None
        return key

    def _read(self) -> Optional[bytes]:
        # Another process may be writing it this moment: wait briefly for all 32 bytes.
        for _ in range(20):
            try:
                with open(self.path, "rb") as fh:
                    key = fh.read(_AUDIT_KEY_BYTES + 1)
            except OSError:
                return None
            if len(key) == _AUDIT_KEY_BYTES:
                return key
            if len(key) > _AUDIT_KEY_BYTES:
                return None
            threading.Event().wait(0.05)
        return None


def _host_only(host_header: str) -> str:
    """``"[::1]:8765"`` -> ``"[::1]"``, ``"localhost:8765"`` -> ``"localhost"``."""
    if host_header.startswith("["):
        return host_header[: host_header.find("]") + 1]
    return host_header.split(":")[0]


def _parse_check(result: str) -> Dict[str, str]:
    """``"OK (5 vectors)"`` -> ``{"status": "OK", "detail": "(5 vectors)"}``."""
    m = _STATUS_RE.match(str(result))
    if not m:
        return {"status": "FAIL", "detail": str(result)}
    return {"status": m.group(1), "detail": m.group(2).strip()}


def _overall(statuses: List[str]) -> str:
    for level in ("FAIL", "WARN", "READY"):
        if level in statuses:
            return level
    return "OK"


def _scores(r) -> Dict[str, float]:
    signals = getattr(r, "signals", None) or {}
    return {
        "semantic": round(float(signals.get("semantic", 0.0)), 6),
        "temporal": round(float(signals.get("temporal", 0.0)), 6),
        "relational": round(float(signals.get("relational", 0.0)), 6),
        "fused": round(float(getattr(r, "score", 0.0)), 6),
    }


def _response_location(loc, response_model):
    """Sanitize a pydantic error ``loc`` against the route's response model.

    Walks the declared response model structure to resolve each part of the location
    against the actual schema.  Keeps integers (list indices), keeps "response" (the
    pydantic root wrapper, always the first element), and replaces any dict-key / extra
    key with ``<key>``. Once something becomes <key>, all subsequent non-integer parts
    are also replaced so nothing data-derived leaks into logs or the 500 body.
    """
    import typing

    def unwrap(tp):
        """Strip Optional/Union wrapping to get the underlying type."""
        origin = typing.get_origin(tp)
        if origin in (typing.Union, type(None)):
            args = typing.get_args(tp)
            # Union may include NoneType; try each arg
            for a in args:
                if a is not type(None):
                    return unwrap(a)
            return tp
        return tp

    def resolve(loc, model_tp, idx=0):
        """Walk the location against the model structure. Returns list of safe parts."""
        out = []
        # Get the origin/annotation for this type
        origin = typing.get_origin(model_tp)
        args = typing.get_args(model_tp)

        while idx < len(loc):
            part = loc[idx]

            if isinstance(part, int):
                # Only treat int as a list index when origin is list/tuple.
                # Otherwise it's an integer dict key → <key>.
                if origin in (list, tuple) or (hasattr(origin, '__origin__') and origin.__name__ in ('List', 'Tuple')):
                    out.append(str(part))
                    # If current type is a list/tuple, descend into item type
                    if args:
                        model_tp = unwrap(args[0])
                        origin = typing.get_origin(model_tp)
                        args = typing.get_args(model_tp)
                        idx += 1
                        continue
                out.append("<key>")
                return out

            # String part — could be a model field or a dict key
            if isinstance(part, str):
                # Check if this is the "response" root (keep only at index 0)
                if part == "response" and idx == 0:
                    out.append(part)
                    idx += 1
                    continue

                # Find the fields of the current model type
                fields = {}
                if hasattr(model_tp, "__annotations__"):
                    for fname, ftype in model_tp.__annotations__.items():
                        fields[fname] = unwrap(ftype)

                if part in fields:
                    out.append(part)
                    # Descend into the field's type
                    model_tp = fields[part]
                    origin = typing.get_origin(model_tp)
                    args = typing.get_args(model_tp)
                    idx += 1
                    continue
                elif hasattr(model_tp, "__annotations__"):
                    # part is not a known field — extra key on a model with extra="forbid"
                    out.append("<key>")
                    return out
                else:
                    # No annotations on this type (dict, Any, etc.) — it's open data
                    out.append("<key>")
                    return out

            # If we can't resolve further, everything after is <key>
            while idx < len(loc):
                p = loc[idx]
                if isinstance(p, int):
                    out.append(str(p))
                else:
                    out.append("<key>")
                idx += 1
            return out

        return out

    result = resolve(list(loc), response_model)

    # If anything became <key>, clamp everything after it to <key> too
    clamped = []
    for part in result:
        if "<key>" in clamped and part not in ("<key>",):
            clamped.append("<key>")
        else:
            clamped.append(part)
    return clamped


def _gemini_key_configured() -> bool:
    key = getattr(config, "gemini_api_key", None)
    return bool(key and key not in ("", "YOUR_API_KEY"))


def _note(request: Request, query: Optional[str] = None, results: Optional[int] = None, **extra) -> None:
    """Attach audit fields to this request; the audit middleware writes them."""
    audit = {}
    if query is not None:
        holder = getattr(request.app.state, "audit_key", None)
        key = holder.get() if holder is not None else None
        if key is not None:  # no key: no hash at all, never an unsalted one
            audit["query_hmac_sha256"] = hmac.new(key, query.encode("utf-8"), hashlib.sha256).hexdigest()
    if results is not None:
        audit["results"] = results
    audit.update(extra)
    request.state.audit = audit


def use_data_dir(path: str) -> str:
    """Make ``path`` the memory folder, exactly as if ``upii`` had been started there.

    The config singleton is loaded from the CWD at import time, so this changes into
    the folder, reloads ``.upii_config.yaml`` from it into the same object every
    module already holds, and pins the store paths as absolute.
    """
    from dataclasses import fields

    from upii.core.config import Config

    root = os.path.abspath(os.path.expanduser(path))
    os.makedirs(root, exist_ok=True)
    os.chdir(root)
    fresh = Config.load()
    for f in fields(Config):
        setattr(config, f.name, getattr(fresh, f.name))
    for name in ("db_path", "vector_store_path", "staging_db_path"):
        setattr(config, name, os.path.abspath(getattr(config, name)))
    return root


# -- app ----------------------------------------------------------------------
def create_app(allowed_hosts: Optional[List[str]] = None, instance: Optional[str] = None) -> FastAPI:
    """Build the API. Security settings are read from the environment here, once.

    ``instance`` is the random per-start value ``upii serve`` also writes to the memory
    folder's discovery file; /health returns it so ``upii ask`` can check that the process
    on the port is the one serving its folder.
    """
    api_key = os.environ.get("UPII_API_KEY") or None
    origins = _env_list("UPII_ALLOWED_ORIGINS")
    hosts = set(LOOPBACK_HOSTS + (allowed_hosts or []) + _env_list("UPII_ALLOWED_HOSTS"))
    exposed = sorted(h for h in hosts if not is_loopback_host(h))
    if exposed and api_key is None:
        # A client can send any Host header, so allowing other names without a key
        # would let anyone who reaches the server read the memory.
        raise RuntimeError(
            f"Refusing to serve {', '.join(exposed)} without UPII_API_KEY "
            "(set by allowed_hosts or UPII_ALLOWED_HOSTS)."
        )

    @asynccontextmanager
    async def lifespan(_app):
        # Register as a reader of the vector store before serving, so offline
        # maintenance refuses while this server runs. Fails closed: no lock, no start.
        from upii.core.errors import StorageError
        from upii.storage.vector import register_reader

        try:
            register_reader(config.vector_store_path)
        except StorageError as e:
            logging.getLogger("upii.api").error("Not starting the UPII API: %s", e)
            raise
        yield

    app = FastAPI(title="UPII local API", version=__version__, lifespan=lifespan)
    app.state.audit_key = _AuditKey()

    write_lock = threading.Lock()  # one writer at a time into SQLite + LanceDB
    jobs: Dict[str, Dict] = {}
    jobs_lock = threading.Lock()
    staging_ready = set()

    def staging():
        from upii.ambient.storage import StagingDB

        stg = StagingDB()
        if stg.db_path not in staging_ready:
            stg.init_db()
            staging_ready.add(stg.db_path)
        return stg

    def write_audit(action: str, details: Dict) -> None:
        try:
            staging().log_audit("api", action, details)
        except Exception as e:  # auditing must never break a request
            logger.warning("API audit write failed: %s", type(e).__name__)

    # -- errors -----------------------------------------------------------
    def error(status_code: int, code: str, detail: str) -> JSONResponse:
        return JSONResponse(status_code=status_code, content={"error": code, "detail": detail})

    # Every error body is a fixed message plus "(ref: <8 hex>)"; the exception itself, with
    # its text, goes to the local log only (logger.exception, same ref).
    def _where(request: Request) -> str:
        route = request.scope.get("route")
        return f"{request.method} {getattr(route, 'path', None) or 'unmatched'}"

    @app.exception_handler(APIError)
    async def _api_error(request: Request, exc: APIError):
        logger.exception("API error %s %s on %s (ref: %s)", exc.status_code, exc.error,
                         _where(request), exc.ref, exc_info=exc)
        return error(exc.status_code, exc.error, exc.detail)

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request: Request, exc: StarletteHTTPException):
        ref = error_ref()
        code = _HTTP_ERROR_CODES.get(exc.status_code, "http_error")
        logger.exception("HTTP error %s %s on %s (ref: %s)", exc.status_code, code,
                         _where(request), ref, exc_info=exc)
        return error(exc.status_code, code,
                     with_ref(_HTTP_ERROR_MESSAGES.get(exc.status_code, "HTTP error."), ref))

    @app.exception_handler(RequestValidationError)
    async def _validation_error(request: Request, exc: RequestValidationError):
        # Location + message only, and only in the log: echoing the input could put a
        # question there.
        ref = error_ref()
        msgs = ["{}: {}".format(".".join(str(p) for p in e.get("loc", ())), e.get("msg", "invalid"))
                for e in exc.errors()]
        logger.exception("Request validation failed on %s at: %s (ref: %s)", _where(request),
                         "; ".join(msgs), ref, exc_info=exc)
        return error(422, "validation_error", with_ref("The request failed validation.", ref))

    @app.exception_handler(ResponseValidationError)
    async def _response_mismatch(request: Request, exc: ResponseValidationError):
        # A handler's output broke its response model. The exception text carries the
        # failing values (passages, paths), so neither the body nor the log gets it:
        # field locations only. Handled here, it is not re-raised to the server log.
        locs = []
        location_failed = False
        route = request.scope.get("route")
        response_model = getattr(route, "response_model", None) if route else None
        for e in exc.errors():
            try:
                parts = _response_location(e.get("loc", ()), response_model or _Response)
            except Exception:
                # The raw loc and this exception (chained to the validation error) can carry
                # the failing values: log neither, and no traceback.
                parts = ["<location>"]
                location_failed = True
            joined = ".".join(parts)
            if joined not in locs:
                locs.append(joined)
        shown = "; ".join(locs[:20]) + ("; ..." if len(locs) > 20 else "")
        # logger.error, not logger.exception, on this path only (T-100 decision): the
        # traceback would carry the failing values into the log.
        ref = error_ref()
        note = (" Could not work out a field location, so it is shown as <location>."
                if location_failed else "")
        logger.error("Response did not match its model on %s %s at: %s (ref: %s)%s",
                     request.method, getattr(route, "path", None) or "unmatched", shown, ref, note)
        return error(500, "internal_error",
                     with_ref(f"Response did not match its declared model at: {shown}", ref))

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception):
        ref = error_ref()
        logger.exception("Unhandled error on %s (ref: %s)", _where(request), ref, exc_info=exc)
        return error(500, "internal_error", with_ref("Internal error.", ref))

    # -- middleware (last added runs first) -------------------------------
    @app.middleware("http")
    async def audit_requests(request: Request, call_next):
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
            return response
        finally:
            if request.method != "OPTIONS":
                route = request.scope.get("route")
                endpoint = getattr(route, "path", None) or "unmatched"
                details = {"method": request.method, "endpoint": endpoint, "status": status}
                details.update(getattr(request.state, "audit", None) or {})
                await run_in_threadpool(write_audit, f"{request.method} {endpoint}", details)

    @app.middleware("http")
    async def loopback_host_guard(request: Request, call_next):
        if _host_only(request.headers.get("host", "")) not in hosts:
            return error(400, "invalid_host", "Host header not allowed; see UPII_ALLOWED_HOSTS")
        return await call_next(request)

    if origins:  # outermost, so error responses carry CORS headers too
        app.add_middleware(
            CORSMiddleware,
            allow_origins=origins,
            allow_methods=["GET", "POST"],
            allow_headers=["Content-Type", "X-API-Key"],
        )

    def require_key(request: Request) -> None:
        if api_key is None:
            return
        sent = request.headers.get("x-api-key", "")
        if not hmac.compare_digest(sent.encode("utf-8"), api_key.encode("utf-8")):
            raise APIError(401, "unauthorized", "Missing or invalid X-API-Key header")

    auth = [Depends(require_key)]

    # -- shared work ------------------------------------------------------
    def retrieve(query: str, limit: int, min_similarity: Optional[float] = None):
        from upii.analysis.search import SearchEngine

        try:
            return SearchEngine().search(query, limit=limit, min_similarity=min_similarity)
        except Exception as e:
            raise APIError(500, "retrieval_failed", "Search failed.") from e

    def document_index(results) -> Dict[str, Dict]:
        from upii.storage.db import DB

        db, out = DB(), {}
        for r in results:
            if r.doc_hash not in out:
                try:
                    out[r.doc_hash] = db.get_document_by_id(r.doc_hash) or {}
                except Exception:
                    out[r.doc_hash] = {}
        return out

    def run_ingest(root: str, recursive: bool, progress: Optional[Dict] = None) -> Dict:
        from upii.analysis.embeddings import Embedder
        from upii.ingestion.chunker import RecursiveChunker
        from upii.ingestion.loader import LocalLoader
        from upii.ingestion.pipeline import ingest_documents
        from upii.storage.db import DB
        from upii.storage.vector import LocalVectorStore

        docs = LocalLoader().load(root)
        if os.path.isdir(root) and not recursive:
            top = os.path.normcase(root)
            docs = (d for d in docs if os.path.normcase(os.path.dirname(os.path.abspath(d.path))) == top)

        try:
            from upii.analysis.nlp import TaskExtractor

            extractor = TaskExtractor()
        except Exception:
            extractor = None
        files: List[Dict] = []

        def tick():
            if progress is not None:
                progress["processed"] = len(files)

        with write_lock:
            db = DB()
            db.init_db()

            def on_result(res):
                entry = {
                    "path": res.doc_path,
                    "status": res.status,
                    "document_hash": res.content_hash,
                    "chunks": res.n_chunks,
                }
                if res.status == "updated":
                    entry["removed_chunks"] = res.removed_chunks
                files.append(entry)
                tick()
                if res.chunks and extractor is not None:
                    # Parity with `upii ingest`: pull tasks out of newly stored chunks.
                    try:
                        tasks = extractor.extract(res.chunks)
                        if tasks:
                            db.add_tasks(tasks)
                    except Exception:
                        pass

            def on_error(doc, exc):
                ref = error_ref()
                logger.exception("Could not ingest a file (ref: %s)", ref, exc_info=exc)
                files.append({"path": doc.path, "status": "error",
                              "document_hash": getattr(doc, "content_hash", None),
                              "chunks": 0, "error": with_ref("Could not ingest this file.", ref)})
                tick()

            ingest_documents(docs, db, LocalVectorStore(), Embedder(), RecursiveChunker(),
                             on_result=on_result, on_error=on_error)

        if not files:
            raise APIError(422, "no_supported_files",
                           "No supported files (.md, .txt, .pdf; .mbox only by direct path) at that path.")

        counts = {s: sum(1 for f in files if f["status"] == s)
                  for s in ("ingested", "updated", "skipped", "error")}
        stored = counts["ingested"] + counts["updated"]
        if stored:
            try:
                from upii.analysis.metrics import MetricsCollector

                MetricsCollector().track_explicit_ingest(stored)
            except Exception:
                pass
        return {"path": root, "recursive": recursive, "summary": counts, "files": files}

    def run_job(job_id: str, root: str, recursive: bool) -> None:
        job = jobs[job_id]
        try:
            result = run_ingest(root, recursive, progress=job["progress"])
            update = {"status": "done", "result": result}
        except APIError as e:
            logger.exception("Ingest job failed: %s (ref: %s)", e.error, e.ref)
            update = {"status": "failed", "error": {"error": e.error, "detail": e.detail}}
        except Exception:
            ref = error_ref()
            logger.exception("Ingest job failed (ref: %s)", ref)
            update = {"status": "failed", "error": {"error": "ingest_failed",
                                                    "detail": with_ref("Ingest failed.", ref)}}
        update["finished_at"] = datetime.now(timezone.utc).isoformat()
        with jobs_lock:
            job.update(update)
        write_audit("job ingest", {"job_id": job_id, "status": update["status"],
                                   "files": len((update.get("result") or {}).get("files", []))})

    # -- endpoints --------------------------------------------------------
    @app.get("/health", dependencies=auth, response_model=HealthResponse, response_model_exclude_unset=True,
             responses={400: _ERROR_BODY, 401: _ERROR_BODY, 405: _ERROR_BODY})
    def health():
        from upii.analysis.diagnostics import Doctor

        checks = {name: _parse_check(res) for name, res in Doctor(redact=True).check_all().items()}
        return {
            "status": _overall([c["status"] for c in checks.values()]),
            "version": __version__,
            "instance": instance,
            "checks": checks,
            "answer_model": {
                # /ask uses "local" unless a request sends local_only=false, in which
                # case it uses the configured provider.
                "default": "local",
                "configured_provider": config.llm_provider,
                "local": {"provider": "ollama", "name": config.llm_model,
                          "status": checks.get("model", {}).get("status")},
                "remote": {"provider": "gemini", "name": config.gemini_model,
                           "key_configured": _gemini_key_configured(),
                           "enabled": config.llm_provider == "remote"},
            },
        }

    @app.post("/ingest", dependencies=auth, response_model=IngestResponse,
              response_model_exclude_unset=True,
              responses={202: {"model": IngestAccepted,
                               "description": "background=true: the job was started"},
                         400: _ERROR_BODY, 401: _ERROR_BODY, 405: _ERROR_BODY,
                         **VALIDATION_422})
    def ingest(req: IngestRequest, request: Request):
        _note(request, query=req.path)
        root = os.path.abspath(os.path.expanduser(req.path))
        if not os.path.exists(root):
            raise APIError(400, "path_not_found", "Path does not exist on the server.")

        if req.background:
            job_id = uuid.uuid4().hex
            with jobs_lock:
                jobs[job_id] = {"job_id": job_id, "status": "running", "path": root,
                                "recursive": req.recursive, "progress": {"processed": 0},
                                "started_at": datetime.now(timezone.utc).isoformat()}
            threading.Thread(target=run_job, args=(job_id, root, req.recursive), daemon=True).start()
            _note(request, query=req.path, job_id=job_id)
            return JSONResponse(status_code=202, content={
                "job_id": job_id, "status": "running", "status_url": f"/ingest/jobs/{job_id}"})

        body = run_ingest(root, req.recursive)
        _note(request, query=req.path, results=len(body["files"]))
        return body

    @app.get("/ingest/jobs/{job_id}", dependencies=auth, response_model=IngestJob, response_model_exclude_unset=True, responses={400: _ERROR_BODY, 401: _ERROR_BODY, 404: _ERROR_BODY, 405: _ERROR_BODY, **VALIDATION_422})
    def ingest_job(job_id: str):
        with jobs_lock:
            job = jobs.get(job_id)
            if job is None:
                raise APIError(404, "job_not_found", "No such ingest job (jobs are kept in memory until restart).")
            return json.loads(json.dumps(job))

    @app.get("/inbox", dependencies=auth, response_model=InboxResponse, response_model_exclude_unset=True, responses={400: _ERROR_BODY, 401: _ERROR_BODY, 405: _ERROR_BODY})
    def inbox(request: Request):
        from upii.ambient.inbox import list_pending

        items = [{"id": e["event_id"], "path": e["file_path"], "type": e["event_type"],
                  "hash": e["content_hash"], "time": e["detected_at"], "status": e["status"]}
                 for e in list_pending(staging())]
        _note(request, results=len(items))
        return {"items": items}

    def inbox_target(event_id: str, request: Request):
        from upii.ambient.inbox import find_event

        _note(request, event_id=event_id)
        stg = staging()
        target = find_event(stg, event_id, exact=True)
        if target is None:
            raise APIError(404, "event_not_found", "No inbox event with that id.")
        return stg, target

    @app.post("/inbox/{event_id}/approve", dependencies=auth, response_model=ApproveResponse,
              response_model_exclude_unset=True, responses={400: _ERROR_BODY, 401: _ERROR_BODY, 404: _ERROR_BODY, 409: _ERROR_BODY, 405: _ERROR_BODY, **VALIDATION_422})
    def inbox_approve(event_id: str, request: Request):
        from upii.ambient import inbox as ops

        stg, target = inbox_target(event_id, request)
        with write_lock:
            res = ops.approve_event(stg, target)
        if res.outcome == ops.WAS_REJECTED:
            raise APIError(409, "already_rejected", "This capture was rejected; it cannot be approved.")
        return {
            "id": event_id,
            "outcome": res.outcome,
            "in_memory": res.outcome in (ops.APPROVED, ops.ALREADY_APPROVED),
            "path": target["file_path"],
            "document_hash": res.content_hash,
            "chunks": res.chunks,
        }

    @app.post("/inbox/{event_id}/reject", dependencies=auth, response_model=RejectResponse,
              response_model_exclude_unset=True, responses={400: _ERROR_BODY, 401: _ERROR_BODY, 404: _ERROR_BODY, 409: _ERROR_BODY, 405: _ERROR_BODY, **VALIDATION_422})
    def inbox_reject(event_id: str, request: Request):
        from upii.ambient import inbox as ops

        stg, target = inbox_target(event_id, request)
        res = ops.reject_event(stg, target)
        if res.outcome == ops.WAS_APPROVED:
            raise APIError(409, "already_approved",
                           "This capture is already in long-term memory; rejecting it would not remove it.")
        return {"id": event_id, "outcome": res.outcome, "path": target["file_path"]}

    @app.post("/search", dependencies=auth, response_model=SearchResponse, response_model_exclude_unset=True, responses={400: _ERROR_BODY, 401: _ERROR_BODY, 405: _ERROR_BODY, **VALIDATION_422})
    def search(req: SearchRequest, request: Request):
        results = retrieve(req.query, req.limit)
        docs = document_index(results)
        out = []
        for rank, r in enumerate(results, start=1):
            doc = docs.get(r.doc_hash, {})
            out.append({
                "rank": rank,
                "text": r.text,
                "document_path": doc.get("source_path"),
                "document_hash": doc.get("content_hash"),
                "doc_id": r.doc_hash,
                "chunk_hash": r.chunk_hash,
                "scores": _scores(r),
            })
        _note(request, query=req.query, results=len(out))
        return {"weights": config.fusion_weights(), "results": out}

    @app.post("/ask", dependencies=auth, response_model=AskResponse, response_model_exclude_unset=True, responses={400: _ERROR_BODY, 401: _ERROR_BODY, 503: _ERROR_BODY, 405: _ERROR_BODY, **VALIDATION_422})
    def ask(req: AskRequest, request: Request):
        _note(request, query=req.question)
        llm = None
        if not req.no_answer:
            from upii.analysis.llm import LocalLLM
            from upii.core.errors import ModelError, ModelUnavailableError

            try:
                # local_only -> always Ollama; otherwise the server's llm_provider setting.
                llm = LocalLLM(provider="local" if req.local_only else None)
            except ModelError as e:
                raise APIError(503, "model_unavailable", "The answer model is not available.") from e
            if req.local_only and llm.is_mock:
                raise APIError(503, "local_model_unavailable",
                               "No local answer model: Ollama is not reachable. "
                               "Start Ollama, or send no_answer=true for retrieval only.")

        # Only passages at or above min_similarity; none -> "not found", no model call.
        eff_min_sim = config.rag_min_similarity if req.min_similarity is None else req.min_similarity
        results = retrieve(req.question, config.rag_max_chunks, eff_min_sim)
        docs = document_index(results)
        sources = []
        for rank, r in enumerate(results, start=1):
            doc = docs.get(r.doc_hash, {})
            src = {
                "rank": rank,
                "document_path": doc.get("source_path"),
                "document_hash": doc.get("content_hash"),
                "chunk_hash": r.chunk_hash,
                "passage": r.text,
            }
            if req.debug:
                src["scores"] = _scores(r)
                src["similarity"] = None if r.similarity is None else round(float(r.similarity), 6)
            sources.append(src)
        _note(request, query=req.question, results=len(sources))

        if llm is None:  # no_answer: retrieval only
            return {"answer": None, "found": bool(sources), "model": None, "sources": sources,
                    "usage": None, "verification": None}
        if not sources:
            from upii.analysis.llm import NOT_FOUND_MESSAGE
            from upii.analysis.verification import verify_answer

            return {"answer": NOT_FOUND_MESSAGE, "found": False, "model": None, "sources": [],
                    "usage": None,
                    "verification": verify_answer(NOT_FOUND_MESSAGE, [], found=False, cited=[]).to_dict(),
                    "detail": f"No passage reached rag_min_similarity {eff_min_sim}; "
                              "no model was called."}

        try:
            answer = llm.answer(req.question, results)
        except ModelUnavailableError as e:
            # Whatever local_only says: no model replied, so there is no answer to return.
            raise APIError(503, "local_model_unavailable",
                           "Local generation failed. "
                           "Check `ollama list`, or send no_answer=true for retrieval only.") from e
        except Exception as e:
            raise APIError(500, "generation_failed", "Answer generation failed.") from e
        # Only the sources the answer cites; a not-found answer lists none.
        cited = [sources[n - 1] for n in answer.cited] if answer.found else []
        usage = answer.usage.to_dict() if answer.usage is not None else None
        if usage is not None:
            # Counts, latency and model name only; the question stays hashed, no text is logged.
            _note(request, query=req.question, results=len(sources), usage=usage)
        verification = answer.verification.to_dict() if getattr(answer, "verification", None) is not None else None
        return {"answer": answer.text, "found": answer.found, "model": _shown_model(request, llm.model_info()), "sources": cited,
                "usage": usage, "verification": verification}

    @app.get("/sources", dependencies=auth, response_model=SourcesResponse, response_model_exclude_unset=True, responses={400: _ERROR_BODY, 401: _ERROR_BODY, 405: _ERROR_BODY})
    def sources(request: Request):
        from upii.storage.db import DB

        if not os.path.exists(config.db_path):
            documents = []  # fresh install: nothing ingested, create nothing
        else:
            db = DB()
            db.init_db()
            documents = [
                {
                    "path": d["path"],
                    "document_hash": d["content_hash"],
                    "source_type": d["source_type"],
                    "ingestion_time": d["ingestion_time"],
                }
                for d in db.list_documents()
            ]
        _note(request, results=len(documents))
        return {"documents": documents}

    @app.get("/audit", dependencies=auth, response_model=AuditResponse, response_model_exclude_unset=True, responses={400: _ERROR_BODY, 401: _ERROR_BODY, 405: _ERROR_BODY, **VALIDATION_422})
    def audit(request: Request, limit: int = Query(50, ge=1, le=500), offset: int = Query(0, ge=0)):
        entries = []
        for row in staging().get_audit_logs(limit=limit, offset=offset):
            raw = row.get("details")
            if isinstance(raw, (str, bytes)):
                try:
                    details = json.loads(raw)
                except (ValueError, TypeError):
                    details = {}  # invalid JSON text → same as main's previous behaviour
            elif raw is None:
                details = {}
            else:
                # Non-string stored value (int/float/bool): pass through to stop 500 crash.
                # This covers SQLite NUMERIC affinity returning raw values instead of JSON text.
                details = raw
            if (row["source_name"] == WATCHER_SOURCE and row["action"] == "error"
                    and isinstance(details, dict)
                    and not _WATCHER_ERROR_RE.match(str(details.get("error", "")))):
                # Rows written before watcher errors were made fixed text hold the
                # exception text; it stays in the local store, not in responses.
                details = dict(details, error=WATCHER_ERROR_TEXT)
            entries.append({"id": row["audit_id"], "timestamp": row["timestamp"],
                            "source": row["source_name"], "action": row["action"], "details": details})
        _note(request, results=len(entries))
        return {"limit": limit, "offset": offset, "entries": entries}

    return app
