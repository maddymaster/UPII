# UPII — your memory, on your machine

**Local-first memory for AI. Ingest your notes and documents, ask questions, and get answers that cite their sources. Your corpus stays on your device unless you choose a remote answer model.**

[![License: AGPL-3.0](https://img.shields.io/badge/License-AGPL--3.0-blue.svg)](https://github.com/maddymaster/UPII/blob/main/LICENSE)
[![Python 3.10–3.12](https://img.shields.io/badge/python-3.10%E2%80%933.12-blue.svg)](https://www.python.org/downloads/)

A real run on the sample corpus in `demo_dataset/` (notes from an invented company), with a local model:

```
$ upii ask "What did we agree with Marrowbank on alerts and reports?"
Asking: What did we agree with Marrowbank on alerts and reports?

Answer:
Based on our call with Marrowbank [1]:

- Alerts: Tomas will move their alerts to the priority SMS route this week to resolve the late-night
batching delays.
- Reports: We agreed to provide per-clinic weekly PDF reports. This is scheduled for the Wrenfield 
3.3 roadmap, and Grace Liu will confirm the release date.

Answered by: qwen3.6:35b-a3b-mtp-q4_K_M (ollama, local)
Tokens: 1119 in, 1071 out · 22.9 s

Sources used:
[1] demo_dataset/meetings/2025-09-15_customer_call_marrowbank.md
    # Customer Call: Marrowbank Clinics Date: 2025-09-15 Attendees: Grace Liu, Tomas Rivera 
(Support), and the Marrowbank operations lead ## Context Marrowbank Clinics runs 42 clinics and uses
about 600 Kestrin hubs to monitor fridge temperatu…
```

The wording of an answer varies from run to run; the sources come from your files.

## Why we built UPII

AI assistants and agents either lose context across sessions, or they ask teams to send private notes and documents to a third-party hosted service. Those hosted pipelines typically retrieve with opaque ranking and return answers with no provenance: you cannot see which file a claim came from, or whether the model guessed.

UPII is an open-source, local-first, inspectable memory engine. It runs on your own machine by default: embeddings, the vector store, metadata, and the answer model stay on-device unless you explicitly choose a remote model.

## How UPII is different from RAG

A typical document-RAG pipeline is a stateless retrieve-then-generate step. Each query embeds the question, pulls the nearest chunks from an index, and asks a model to write an answer. The index is often rebuilt or hosted elsewhere; the next session starts from whatever that service still holds; citations, abstention, and consent are optional extras.

UPII is a persistent, local-first memory layer. You ingest once into a folder on disk. Later questions, from the CLI, the overlay, MCP clients, or the local HTTP API, read that same store.

| | Typical document RAG | UPII |
|---|---|---|
| Where it runs | Index and model are often remote services | Embeddings ([sentence-transformers](https://www.sbert.net/) MiniLM), vector store ([LanceDB](https://lancedb.com/)), metadata (SQLite), and the answer model ([Ollama](https://ollama.com)) run on-device by default |
| Session lifetime | Retrieval is scoped to one request | Memory lives in the current folder (`upii.db`, `upii_vectors/`, `staging.db`) and is reused across sessions |
| Ingestion | Chunk IDs are often assigned per run | Deterministic: `doc_id` and `chunk_id` are content-addressed; re-ingesting the same corpus reproduces the same hashes |
| Chunk ownership | Chunk identity is usually independent of which file still holds the text | Each document keeps its own chunk row, keyed by `(chunk_id, doc_id)`. Identical text in two files stays isolated; editing or removing one file leaves the other intact |
| Citations | The answer may omit the source file and passage | `upii ask` lists the file and the passage the answer cited. An uncited answer shows the closest passage, labelled as not cited. UPII never invents a citation |
| Missing evidence | The model can answer from general knowledge | If no passage reaches `rag_min_similarity` (default `0.20`), or the model abstains, UPII says **Not found in your memory** |
| Capture | New files are indexed as soon as they are seen | Ambient filesystem and calendar events wait in an approval inbox (`upii inbox`). Email bodies ingested from a `.mbox` file have sensitive fields redacted before they are stored |
| Cost of an answer | Token counts and latency are not part of the retrieval contract | `upii ask`, MCP `upii_ask`, and HTTP `POST /ask` report input tokens, output tokens, and latency when a model ran |

A remote LLM (Gemini) is optional, off by default, and used only when you set `llm_provider: remote`. The passages retrieved for a question are then sent to it.

## How UPII helps AI agents run with better memory

Coding assistants and other agents lose the previous session unless something outside the chat window holds it. UPII is that store, on the same machine.

- **Claude Desktop, Claude Code, and Cursor** talk to UPII over MCP. Install the extra, enable the server, and point the client at `upii mcp serve`. The server is read-only, runs on stdio, and is off until you run `upii mcp enable`. It exposes `upii_search`, `upii_ask`, and `upii_list_sources`. `upii_ask` returns the answer, cited chunks (`chunk_id`, `doc_path`, `source`), the model, and a `usage` object (`input_tokens`, `output_tokens`, `latency_ms`). If nothing in memory answers the question, it returns `Not found in your memory.` with no citations.
- **Any local process** can call the HTTP API from `upii serve` (`http://127.0.0.1:8765` by default). `POST /ask` returns `answer`, `found`, cited `sources`, `model`, and `usage`. `POST /search` returns ranked passages with document path, hashes, and scores.
- **Scripts and terminals** use `upii ask`. The CLI prints `Answered by: …`, then `Tokens: N in, M out · T s`, then the cited files and passages.

Because the store is a folder on disk, the next session of the same agent — or a different client pointed at the same folder — reads the same memory. Answers stay tied to files you ingested. When evidence is missing, the agent receives `Not found in your memory.` Token and latency counts on each answered call make the cost of that memory visible.

Client setup, including the working-directory caveat for Claude Desktop and Claude Code, is in [docs/mcp_setup.md](https://github.com/maddymaster/UPII/blob/main/docs/mcp_setup.md).

## Status

Early preview. The core capture, retrieval and ambient stack works and is tested, but
interfaces are still moving.

**Known gaps — worth knowing before you judge the claims below:**
- **The relational retrieval signal is on by default at weight 0.15.** Ingestion populates a
  local knowledge graph (people/orgs/projects) and `upii knowledge --graph` renders it. The
  relational score now adds up IDF-weighted matches across the entities named in the query and
  ignores entities that appear in more than 15% of chunks, so a chunk that merely mentions a
  common name is no longer boosted over a better semantic match. Defaults are semantic 1.00,
  temporal 0.10, relational 0.15. Change them per query with `upii ask --w-relational`.

## Retrieval and capture details

- **More than cosine similarity.** The Context Rehydrator is built to fuse three signals — semantic (vectors), temporal ("what was I working on last week"), and relational (a local knowledge graph of people, projects, orgs, populated on ingest) — into one ranked context window, with per-signal contributions visible via `upii ask --debug`. Retrieval is measured on a committed labelled set; [eval/README.md](https://github.com/maddymaster/UPII/blob/main/eval/README.md) shows how to reproduce it with one command. The relational signal defaults to weight 0.15 (see [Status](#status)).
- **Consent-gated ambient capture.** A filesystem watcher keeps memory current, but sources are explicitly enabled and ambient events pass through an approval inbox before entering durable memory. Calendar events are staged the same way. Email bodies from a `.mbox` ingest have passport/ID values, card numbers, phone numbers, email addresses, and URLs redacted before storage.
- **Graceful degradation.** No GPU, no API key, no internet? Retrieval still works. Without Ollama, `upii ask` says that no model is available, and `upii ask --no-answer` still shows the matching passages. It never prints a stand-in answer.
- **Reproducible hashes.** Re-ingesting the same corpus reproduces the same chunk hashes (`tests/test_chunk_determinism.py`). Citations stay stable across re-indexes; re-embedding is cache-safe.

## Quickstart

Requires Python 3.10–3.12.

### From PyPI

Run `pip install upii` for the latest compatible release. To install this release specifically, run `pip install upii==0.11.0`.

```bash
pip install upii            # or: pipx install upii
```

Then ingest your own notes from the folder you want to use as memory:

```bash
upii doctor                 # verify the local stack (db, vectors, model, disk)
upii ingest ./notes --recursive
upii search "Marrowbank alerts"
upii ask "What did we agree with Marrowbank on alerts and reports?"
```

The sample corpus `demo_dataset/` ships in the [GitHub repository](https://github.com/maddymaster/UPII), not in the PyPI package. Clone the repo to run the demo commands below.

### From source

```bash
git clone https://github.com/maddymaster/UPII && cd UPII
python3.12 -m venv venv && source venv/bin/activate   # Windows: venv\Scripts\activate
pip install -e ".[dev]"
pytest tests/ -q
```

Then try it on the sample corpus:

```bash
upii doctor                 # verify the local stack (db, vectors, model, disk)
upii ingest demo_dataset --recursive
upii search "Marrowbank alerts"
upii ask "What did we agree with Marrowbank on alerts and reports?"
```

UPII reads and writes memory in the current folder, so run these from the folder you want to
use as memory. [docs/demo_runbook.md](https://github.com/maddymaster/UPII/blob/main/docs/demo_runbook.md) walks through a full demo of
`upii ask` and the desktop overlay.

### Models

First run downloads the embedding model (`all-MiniLM-L6-v2`) — the only download UPII ever needs. Once it is cached, UPII sets `HF_HUB_OFFLINE=1` and `TRANSFORMERS_OFFLINE=1` for itself, so it never waits on a Hugging Face check and works with no network. To let it check for model updates, set `HF_HUB_OFFLINE=0` (any value you set yourself is left alone). For local reasoning, install [Ollama](https://ollama.com) and `ollama pull llama3.2` (the default answer model); without it, retrieval still works (`upii ask --no-answer`), and `upii ask` says that no model is available.

To use another local model, set it in `.upii_config.yaml` in your memory folder, for example
`llm_model: qwen3.6:35b-a3b-mtp-q4_K_M` (the model in the example above). Larger local models
tend to cite their sources more reliably.

## Usage

```bash
upii ingest ./notes --recursive   # build memory from a directory (idempotent)
upii search "Marrowbank alerts"   # ranked passages from memory
upii ask "…"                      # answer over your corpus, with its sources
upii write "follow-up" --target email   # synthesize in your voice
upii watch ./inbox                # ambient capture (consent-gated)
upii inbox                        # approve/reject ambient captures
upii knowledge --graph            # render the local knowledge graph to HTML
upii sources list                 # manage enabled sources
upii metrics show                 # observability
upii overlay                      # desktop overlay (needs the overlay extra)
upii mcp serve                    # MCP server on stdio (needs the mcp extra)
upii serve                        # local HTTP API (needs the api extra)
upii doctor                       # health check
```

Run `upii --help` for the full command set.

**Answer model.** Answers come from Ollama on this machine unless you explicitly choose
the remote model. Setting `GEMINI_API_KEY` on its own changes nothing:

```yaml
# .upii_config.yaml in your memory folder
llm_provider: local     # local (default, Ollama) | remote (Gemini; also needs GEMINI_API_KEY)
```

`UPII_LLM_PROVIDER=local|remote` overrides the file.

**Not found.** Answers only use passages whose cosine similarity to the question is at
least `rag_min_similarity` (default `0.20`, in `.upii_config.yaml`). If none qualify,
`upii ask` says so and no model is called:

```
$ upii ask "What is the capital of Australia?"
Asking: What is the capital of Australia?

Not found in your memory (no passage reached rag_min_similarity 0.20; no model was called)
```

The model is also told to abstain when the passages don't contain the answer; UPII then shows
*Not found in your memory.* and lists no sources. A not-found answer is never filled in from the
model's general knowledge. Sources are listed only when the answer cites them; an answer that
cites nothing shows the closest passage, labelled as not cited.
`python eval/run_abstention_eval.py` re-checks the threshold. Every answer says which model produced
it: `upii ask` and `upii write` print `Answered by: …`, and the MCP server, overlay and HTTP API
return a `model` field. When a model ran, `upii ask` also prints token counts and latency; MCP
`upii_ask` and HTTP `POST /ask` return the same counts in `usage`. `upii doctor` reports the configured provider.

### Desktop overlay

A small always-on-top window for asking your memory from any app. It uses the memory in the
folder you start it from. Optional extra:

```bash
pip install "upii[overlay]"      # from source: pip install -e ".[overlay]"
cd <your memory folder>
upii overlay                      # Cmd+Shift+K (Ctrl+Shift+K elsewhere) shows or hides it
```

Escape hides the window. On macOS the global hotkey needs your terminal app allowed in System
Settings > Privacy & Security > Accessibility. Answers list only the sources they cite; an
answer that cites nothing shows the closest passage, labelled as not cited. The answer line says
"answered on this device" only when a local model on this machine produced the answer; a remote
model is named as remote. `upii overlay --debug` turns on the web inspector (development only).

### MCP server

UPII includes a read-only [MCP](https://modelcontextprotocol.io) server, so MCP clients can search
and ask your local memory. It runs on stdio and is off by default:

```bash
pip install "upii[mcp]"          # from source: pip install -e ".[mcp]"
upii mcp enable                   # off by default; upii mcp disable turns it off
upii mcp status                   # enabled state, per-tool scopes, exposure
upii mcp serve                    # your MCP client starts this
```

[docs/mcp_setup.md](https://github.com/maddymaster/UPII/blob/main/docs/mcp_setup.md) covers client setup for Claude Desktop, Claude Code, and Cursor, and the tools the server exposes.

### HTTP API

A small local API so a web app can use UPII without the command line. It runs the same
in-process code as the CLI and never shells out. Optional extra (Python 3.10–3.12):

```bash
pip install "upii[api]"          # from source: pip install -e ".[api]"
upii serve                        # http://127.0.0.1:8765, localhost only; memory = current folder
upii serve --host 127.0.0.1 --port 8765 --data-dir ~/my-memory   # or name the memory folder
```

Memory lives in the folder `upii serve` starts in (or `--data-dir`), exactly as for the CLI:
`upii.db`, `upii_vectors/`, `staging.db` and `.upii_config.yaml` are all read from there.
Interactive docs are at `http://127.0.0.1:8765/docs` while the server runs.

Settings, all read from the environment when the server starts:

| Variable | Effect |
|---|---|
| `UPII_API_KEY` | `UPII_API_KEY` requires an `X-API-Key` header on UPII application endpoints (401 on failure). FastAPI’s documentation and schema routes remain accessible. |
| `UPII_ALLOWED_ORIGINS` | Comma-separated origins allowed by CORS, e.g. `http://localhost:3000`. CORS is off otherwise. |
| `UPII_ALLOWED_HOSTS` | Extra `Host` names to accept beyond `localhost` / `127.0.0.1`; only needed when binding another interface. Other hosts get `400` (DNS-rebinding guard). |

The server attempts to record non-OPTIONS requests that pass the host guard in staging.db, including method, endpoint, status, time and result counts where available. For queries it records HMAC-SHA-256 when the audit key is available. The audit fields omit raw queries, document text and keys. UPII API errors use `error` and `detail`.

The examples below use `U=http://127.0.0.1:8765` and `J='Content-Type: application/json'`;
add `-H "X-API-Key: $UPII_API_KEY"` when a key is set.

```bash
# Health: doctor checks per component (READY/OK/WARN/FAIL), version, answer model.
curl -s $U/health

# Ingest a path on this machine (no uploads). Per-file status: ingested/updated/skipped/error.
curl -s -X POST $U/ingest -H "$J" -d '{"path": "/Users/me/notes", "recursive": true}'
# Long ingest: run it as a job and poll the returned status_url.
curl -s -X POST $U/ingest -H "$J" -d '{"path": "/Users/me/notes", "background": true}'
curl -s $U/ingest/jobs/<job_id>

# Approval inbox for ambient captures (from `upii watch`).
curl -s $U/inbox
curl -s -X POST $U/inbox/<id>/approve
curl -s -X POST $U/inbox/<id>/reject

# Ranked passages with document path and hash, chunk hash, per-signal scores and weights.
curl -s -X POST $U/search -H "$J" -d '{"query": "Project Omega deadline", "limit": 10}'

# Answer with sources. local_only (default true) never uses a remote model and returns
# 503 if no local model is available. "found": false (with no sources) means nothing in
# memory answers it; "sources" lists only passages the answer cites.
# local_only=false uses the configured llm_provider
# (remote only if set to remote, see "Answer model" above); no_answer=true returns retrieval only.
curl -s -X POST $U/ask -H "$J" -d '{"question": "What is Project Omega about?", "no_answer": false, "local_only": true}'

# Ingested documents with path, hash and ingestion time.
curl -s $U/sources

# Audit trail, newest first.
curl -s "$U/audit?limit=50&offset=0"
```

## How it works

1. You (or an approved ambient source) ingest files.
2. The ingestion engine hashes and deduplicates each document in SQLite, the source of truth.
3. A deterministic chunker splits the document. Local embeddings are written to LanceDB.
4. On ask or search, the rehydrator ranks passages with semantic, temporal, and relational signals.
5. A local Ollama model (or an optional remote model, if you chose one) writes an attributed answer.

Every write path — `ingest`, watch-approve — flows through a single deterministic pipeline (`src/upii/ingestion/pipeline.py`):

- **Identity is content-addressed.** `doc_id = hash(content)`, `chunk_id = hash(chunk_text, config)`. No random UUIDs, no wall-clock, no path dependence. Same input ⇒ same memory state.
- **Per-document chunk isolation.** Chunk rows are keyed by `(chunk_id, doc_id)`. Shared text keeps a separate row per document, so delete and edit stay scoped to that file.
- **Dedup** — re-ingesting unchanged bytes that are already fully indexed, without `--force`, writes no chunks or vectors; it may still record the file's path or clear an earlier version of that file. A forced ingest, or one that finishes an interrupted ingest, writes them again. Files with identical bytes share one stored document that records every path with its own file type, so editing or removing one copy keeps the content for the other copies, within the known limits. Listings and filters use the stored document's recorded path and type until a path is released. The other copies are checked on disk only when a file lets go of its content (an edit, or `remove_document(path=...)`); a copy is kept with a warning if it cannot be read, or if it is not found and its folder is missing or cannot be listed; a missing file with `#` in its name is kept without a warning. A file that cannot be reached is not always told apart from a deleted one (see the changelog for the known limits).
- **Edit** — an edit that introduces new content re-chunks the whole file; unchanged chunks keep their hashes under the same settings; the prior version (chunks + vectors + metadata) is purged once no other file still holds it.
- **Delete** — removal cleans chunks, vectors, and metadata together once no other file still holds the content.
- **Repair** — if an ingest is interrupted before its vectors are written, ingesting the same files again with the same chunk settings completes it and keeps existing tasks. This covers documents marked as unfinished by this version only. A partly written vector batch, an interrupted delete, a forced batch of identical files, changed chunk settings and concurrent writers are not repaired automatically.

Reproduce it yourself:

```bash
pytest tests/test_chunk_determinism.py tests/test_incremental.py -q   # ingest → re-ingest → identical hashes
python scripts/bench/scale_check.py --docs 500 --paras 60              # scale + hash-reproducibility report
```

### Memory benchmark (draft)

`bench/memory/` runs long-conversation memory benchmarks (LoCoMo, and LongMemEval-S, which is wired
up but not yet run) through a pinned copy of Mem0's open-source
[memory-benchmarks](https://github.com/mem0ai/memory-benchmarks) harness. It compares four memory
backends: full history, plain vector search, Mem0 open source and upii. The harness and both datasets
are pinned by commit and SHA-256 (`bench/memory/HARNESS.lock`). By default the answer model and the
judge model run locally in Ollama, so nothing leaves the machine.

Scores are not published in this repository. The method is a draft; `bench/memory/METHOD.md` explains
what is measured and how it differs from the harness. LoCoMo is licensed CC BY-NC 4.0 (non-commercial
use). Every run reports tokens per answer alongside accuracy.

```bash
python3.12 -m venv bench/memory/.venv
bench/memory/.venv/bin/pip install -e . -r bench/memory/requirements.txt
bench/memory/.venv/bin/python bench/memory/fetch.py                    # pinned harness + datasets
bench/memory/.venv/bin/python -m pytest bench/memory/tests -q          # offline tests
```

## At a glance

| | UPII |
|---|---|
| Corpus stays on device | ✅ unless you choose a remote answer model |
| Answers list the passages they cite | ✅ uncited answers show the closest passage, labelled |
| Reproducible ingestion (stable hashes) | ✅ |
| Per-document chunk isolation | ✅ rows keyed by `(chunk_id, doc_id)` |
| Temporal + relational retrieval signals | ✅ both built; relational on by default at weight 0.15 ([status](#status)) |
| Works fully offline | ✅ with a local model |
| Consent-gated ambient capture | ✅ |
| Token and latency when a model ran | ✅ CLI `upii ask`, MCP `upii_ask`, HTTP `POST /ask` |

## Contributing

Issues and PRs welcome. Start with:

```bash
pip install -e ".[dev]" && pytest tests/ -q
```

Hard constraints for any change: local-first (no required cloud dependency), deterministic ingestion (same input ⇒ same chunk hashes), and consent-gating for any ambient capture path. See `tests/test_chunk_determinism.py` for the invariants that must hold.

UPII is offered under two licences (see below), so before a pull request from you can be merged we will ask you to agree in writing that DataFrontier may offer your contribution under both.

## License

Copyright © 2026-2027 DataFrontier Innovations Private Limited.

UPII is free software under the [GNU Affero General Public License, version 3](https://github.com/maddymaster/UPII/blob/main/LICENSE). If you change UPII and distribute it, or let others use your changed version over a network, you must offer them its source code under the same licence.

UPII is built for one developer's personal projects: one user on one machine, without support. Companies that need team features, support, or terms other than the AGPL can get a commercial licence from DataFrontier. See [COMMERCIAL.md](https://github.com/maddymaster/UPII/blob/main/COMMERCIAL.md).

Releases up to and including 0.10.1, and all code published in this repository before this change, stay available under the MIT licence.
