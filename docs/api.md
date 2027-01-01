# Local HTTP API: responses

`upii serve` starts a local HTTP API (FastAPI) on the loopback address. Every success
response has a declared model in `src/upii/api/server.py`, and the OpenAPI schema
(`GET /openapi.json` on a running server) lists them. This page says what each field holds.

Rules that apply to every endpoint:

- A field marked **sometimes** is left out of the body when it does not apply. It is never
  sent as `null` in its place. Every other field is always present; "or null" means it can be
  `null`.
- A response never has keys that are not listed here: the models refuse unknown keys.
- Every error, from any endpoint, is `{"error": "<code>", "detail": "<text>"}` with a 4xx
  or 5xx status; both fields are strings. Every endpoint declares its non-200/422 statuses
  via FastAPI's ``responses`` parameter (400, 401, 404, 405, 409, 503), and the openapi.json
  spec includes these declarations resolved to the ``ErrorBody`` schema. Statuses not on a
  route are omitted from that route's declaration. Its ``error`` field is
  `validation_error` (the request failed validation; ``detail`` lists the failing fields) or,
  on `POST /ingest`, `no_supported_files`.
- If a response ever fails its own model (a server bug), the reply is
  `500 {"error": "internal_error", "detail": "Response did not match its declared model at: <locations>"}`.
  It names field locations only (for example `response.results.0.scores.fused`), never the
  values. Dict-key parts that cannot be resolved against the model are replaced with `<key>`
  (for example `response.weights.<key>`) so no input value leaks into the body or log. If a
  location cannot be worked out at all, it is shown as `<location>`. The server log gets one
  line with the same locations (saying when one is shown as `<location>`) and no traceback.
- With `UPII_API_KEY` set, every endpoint needs the `X-API-Key` header.

## GET /health → `HealthResponse`

| Field | Type | Holds |
|---|---|---|
| `status` | string | Overall: `FAIL`, `WARN`, `READY` or `OK` (worst check wins) |
| `version` | string | UPII version |
| `instance` | string or null | Per-start id written by `upii serve` (null when not started by it) |
| `checks` | object of `Check` | One entry per doctor check: `sqlite`, `vector_db`, `disk`, `model`, `embedding`, `ingestion` |
| `checks.<name>.status` | string | `OK`, `READY`, `WARN` or `FAIL` |
| `checks.<name>.detail` | string | The rest of the doctor line, e.g. `(5 vectors)` |
| `answer_model.default` | string | Always `local`: what /ask uses unless a request sends `local_only=false` |
| `answer_model.configured_provider` | string | `llm_provider` setting (`local` or `remote`) |
| `answer_model.local` | object | `provider` (`ollama`), `name`, `status` (the `model` check status, or null) |
| `answer_model.remote` | object | `provider` (`gemini`), `name`, `key_configured` (bool), `enabled` (bool) |

`key_configured` says whether a key is set. The key itself is never returned.

## POST /ingest → `IngestResponse` (200) or `IngestAccepted` (202)

200, when `background` is false:

| Field | Type | Holds |
|---|---|---|
| `path` | string | Absolute path of the folder or file on the server |
| `recursive` | bool | As sent |
| `summary` | object | Counts: `ingested`, `updated`, `skipped`, `error` |
| `files[]` | list | One entry per file |
| `files[].path` | string | Absolute path of the file |
| `files[].status` | string | `ingested`, `updated`, `skipped` or `error` |
| `files[].document_hash` | string or null | SHA-256 of the file content |
| `files[].chunks` | int | Chunks stored |
| `files[].removed_chunks` | int | **Sometimes**: only when `status` is `updated` |
| `files[].error` | string | **Sometimes**: only when `status` is `error`; exception type and message |

202, when `background` is true: `job_id`, `status` (`running`), `status_url`.

## GET /ingest/jobs/{job_id} → `IngestJob`

`job_id`, `status` (`running`, `done` or `failed`), `path` (absolute), `recursive`,
`progress.processed` (files so far), `started_at` (ISO 8601). **Sometimes**: `result`
(an `IngestResponse`, when done), `error` (`{error, detail}`, when failed), `finished_at`
(when finished). Jobs are kept in memory until the server restarts.

## GET /inbox → `InboxResponse`

`items[]`: pending captures, each `id`, `path` (absolute), `type` (event type), `hash`
(content SHA-256 or null), `time` (when detected), `status`.

## POST /inbox/{event_id}/approve → `ApproveResponse`

`id`, `outcome`, `in_memory` (bool), `path` (absolute), `document_hash` (or null), `chunks`.

## POST /inbox/{event_id}/reject → `RejectResponse`

`id`, `outcome`, `path` (absolute).

## POST /search → `SearchResponse`

| Field | Type | Holds |
|---|---|---|
| `weights` | object of number | Fusion weights: `semantic`, `temporal`, `relational` |
| `results[].rank` | int | 1-based |
| `results[].text` | string | The chunk text |
| `results[].document_path` | string or null | Absolute path of the source file |
| `results[].document_hash` | string or null | SHA-256 of the source file |
| `results[].doc_id` | string | Document id |
| `results[].chunk_hash` | string | SHA-256 of the chunk |
| `results[].scores` | object | `semantic`, `temporal`, `relational`, `fused` |

## POST /ask → `AskResponse`

The request takes an optional `min_similarity` from 0 to 1. Left out or null, the server uses
`rag_min_similarity` (default `0.20`; the `UPII_RAG_MIN_SIMILARITY` environment variable
overrides it, and a value outside 0 to 1 there is ignored).

| Field | Type | Holds |
|---|---|---|
| `answer` | string or null | The answer; `Not found in your memory.` when nothing was found; null with `no_answer` |
| `found` | bool | False for a not-found answer |
| `model` | object or null | `name`, `provider`, `location` of the model that answered; null when none was called |
| `sources[]` | list | Cited passages only (all retrieved passages with `no_answer`) |
| `sources[].rank` | int | Rank in retrieval |
| `sources[].document_path` | string or null | Absolute path of the source file |
| `sources[].document_hash` | string or null | SHA-256 of the source file |
| `sources[].chunk_hash` | string | SHA-256 of the chunk |
| `sources[].passage` | string | The passage text |
| `sources[].scores` | object | **Sometimes**: only with `debug=true` |
| `sources[].similarity` | number or null | **Sometimes**: only with `debug=true` |
| `usage` | object or null | Null when no model was called |
| `usage.input_tokens`, `usage.output_tokens` | int | Token counts (both calls added when the answer was re-asked) |
| `usage.latency_ms` | int | Wall-clock time of the model call(s) |
| `usage.model` | string | Model name |
| `usage.estimated` | bool | True when the model gave no counts and they were estimated |
| `verification` | object or null | Check of the answer against the passages it cites; null with `no_answer` |
| `verification.verified` | bool | Sources matched: every sentence shares enough words with the passages it cites, and the quotations found in it are in one of them. This compares words and does not prove a claim; see the known gaps in `demo_attributed_synthesis.md` |
| `verification.groundedness_score` | number | Share of supported sentences, 0 to 1 |
| `verification.citation_validity` | number | Share of the citation numbers given that exist, 0 to 1 |
| `verification.cited_count` | int | Sources cited |
| `verification.stripped_citations` | list of int | Citation numbers removed because no such source was given |
| `verification.ungrounded_count`, `verification.uncited_count` | int | Sentences not supported, and those of them with no citation |
| `verification.sentences[]` | list | `text`, `cited`, `supported`, `overlap`, `quoted_spans_ok`, `reason` (`supported`, `uncited`, `no_content`, `low_overlap`, `unverified_quote`) |
| `detail` | string | **Sometimes**: only when no passage reached `min_similarity` |

Check `found` first: for a not-found answer nothing was claimed, so `verified` is true and both
scores are 1. When no local model replies, at the first call or when the answer is asked again for
citations, the reply is `503 local_model_unavailable` whatever `local_only` says. A request that finds
no passage needs no model and still returns 200 with `local_only: false`.

`usage` holds counts, latency and the model name only, never prompt or answer text.

## GET /sources → `SourcesResponse`

`documents[]`: `path` (absolute), `document_hash`, `source_type`, `ingestion_time`.

## GET /audit → `AuditResponse`

`limit`, `offset`, and `entries[]`: `id`, `timestamp`, `source` (`api`, `inbox`, or an
ambient source name), `action`, `details` (the stored JSON value as-is: normally an object, but it can be any
JSON value, including `null` or a list; an empty value comes back as `{}`). The API writes only the
method, endpoint, status, result count, a SHA-256 of the query (or of the ingest path), and
ids; `/ask` also adds `usage`. Other writers can put more in `details`: inbox approve and
reject entries carry the captured file's path, watcher captures carry the path and a short
hash, and watcher errors carry the exception message.

## What can leave the machine through these responses

The API serves the local machine (loopback hosts only unless `UPII_ALLOWED_HOSTS` is set).
Anyone who can call it can read:

- **Absolute file paths**: /ingest, /ingest/jobs, /inbox, approve, reject, /search,
  /ask sources, /sources, and /audit `details`.
- **Memory content**: /search `text`, /ask `passage` and `answer`.
- **Exception text**: `files[].error`, a failed job's `error.detail`, `/health` check details
  (a FAIL can name the database path), and error bodies such as `internal_error` and
  `retrieval_failed`, which carry the exception message (except a response that fails its
  model, which names locations only).

Set `UPII_API_KEY` before allowing any non-loopback host.
