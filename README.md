# UPII — your memory, on your machine

**Local-first memory for AI. Ingest your notes and documents, ask questions, and get answers that cite their sources. Your corpus stays on your device unless you choose a remote answer model.**

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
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

## Status

Early preview. The core capture, retrieval and ambient stack works and is tested, but
interfaces are still moving.

**Known gaps — worth knowing before you judge the claims below:**
- **The relational retrieval signal is off by default.** Ingestion populates a local
  knowledge graph (people/orgs/projects) and `upii knowledge --graph` renders it, but on
  the retrieval eval, letting the relational signal re-rank is not yet net-positive (it can
  boost a chunk that merely *mentions* a query entity over a better semantic match), so its
  fusion weight defaults to 0. Raise it per query with `upii ask --w-relational`.

## Why UPII

Most RAG and "second brain" tools upload your corpus to someone else's cloud and rent your own memory back to you. UPII inverts that:

- **Local by default.** Embeddings ([sentence-transformers](https://www.sbert.net/) MiniLM), vector store ([LanceDB](https://lancedb.com/)), metadata (SQLite), and reasoning ([Ollama](https://ollama.com)) run on-device. A remote LLM (Gemini) is optional, off by default, and used only when you set `llm_provider: remote`; the passages retrieved for a question are then sent to it.
- **Answers show their sources.** When the answer cites passages, `upii ask` lists them under *Sources used* with the file and the passage. When the model answers without citing anything, UPII shows the closest passage instead, labelled *Closest passage (not cited by the model)*, and never invents a citation. When nothing in memory answers the question, UPII says *Not found in your memory* rather than answering from general knowledge.
- **Deterministic, reproducible memory.** Chunk IDs are a pure function of content + config. Re-ingesting the same corpus reproduces the same chunk hashes (`tests/test_chunk_determinism.py`). Citations stay stable across re-indexes; re-embedding is cache-safe.
- **More than cosine similarity.** The Context Rehydrator is built to fuse three signals — semantic (vectors), temporal ("what was I working on last week"), and relational (a local knowledge graph of people, projects, orgs, populated on ingest) — into one ranked context window, with per-signal contributions visible via `upii ask --debug`. Retrieval is measured on a committed labelled set; [eval/README.md](eval/README.md) shows how to reproduce it with one command. The relational signal is weight-0 by default (see [Status](#status)).
- **Consent-gated ambient capture.** A filesystem watcher keeps memory current, but sources are explicitly enabled and ambient events pass through an approval inbox before entering durable memory.
- **Graceful degradation.** No GPU, no API key, no internet? Retrieval still works. Without Ollama, `upii ask` returns a deterministic mock answer that is labelled as simulated.

## Quickstart

Requires Python 3.10–3.12.

### From source (recommended)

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
use as memory. [docs/demo_runbook.md](docs/demo_runbook.md) walks through a full demo of
`upii ask` and the desktop overlay.

### From PyPI

```bash
pip install upii            # or: pipx install upii
```

The PyPI release is older than this repository and lacks recent features described here (for
example `upii overlay`, the token line and the closest-passage fallback). Install from source to
get them.

### Models

First run downloads the embedding model (`all-MiniLM-L6-v2`) — the only download UPII ever needs. Once it is cached, UPII sets `HF_HUB_OFFLINE=1` and `TRANSFORMERS_OFFLINE=1` for itself, so it never waits on a Hugging Face check and works with no network. To let it check for model updates, set `HF_HUB_OFFLINE=0` (any value you set yourself is left alone). For local reasoning, install [Ollama](https://ollama.com) and `ollama pull llama3.2` (the default answer model); without it, UPII falls back to retrieval + a labelled mock answer, so it always responds.

To use another local model, set it in `.upii_config.yaml` in your memory folder, for example
`llm_model: qwen3.6:35b-a3b-mtp-q4_K_M` (the model in the example above). Larger local models
tend to cite their sources more reliably.

## Usage

```bash
upii ingest ./notes --recursive   # build memory from a directory (idempotent)
upii search "Marrowbank alerts"   # semantic + attributed retrieval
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
return a `model` field. `upii doctor` reports the configured provider.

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

[docs/mcp_setup.md](docs/mcp_setup.md) covers client setup and the tools it exposes.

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
| `UPII_API_KEY` | When set, every request must send it as an `X-API-Key` header (`401` otherwise). |
| `UPII_ALLOWED_ORIGINS` | Comma-separated origins allowed by CORS, e.g. `http://localhost:3000`. CORS is off otherwise. |
| `UPII_ALLOWED_HOSTS` | Extra `Host` names to accept beyond `localhost` / `127.0.0.1`; only needed when binding another interface. Other hosts get `400` (DNS-rebinding guard). |

Every request is appended to the local audit trail (the `audit_logs` table in `staging.db`,
the same trail the approval inbox writes): endpoint, time, status, result count and a
SHA-256 of the query. The query text, document text and keys are never logged. Errors
always look like `{"error": "<code>", "detail": "<message>"}`.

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

```mermaid
graph TD
    User[User / Ambient Sources] -->|ingest| IngestionEngine
    User -->|ask / search| Rehydrator

    subgraph "Everything runs locally"
        IngestionEngine -->|hash + dedup| MetadataStore[(SQLite — source of truth)]
        IngestionEngine -->|deterministic chunking| Chunker
        Chunker -->|local embeddings| Embedder
        Embedder -->|store vectors| VectorStore[(LanceDB)]

        Rehydrator -->|semantic| VectorStore
        Rehydrator -->|temporal + relational| MetadataStore
        Rehydrator -->|fused context| LLM[Ollama local / optional remote]
        LLM -->|attributed answer| User
    end
```

Every write path — `ingest`, watch-approve — flows through a single deterministic pipeline (`src/upii/ingestion/pipeline.py`):

- **Identity is content-addressed.** `doc_id = hash(content)`, `chunk_id = hash(chunk_text, config)`. No random UUIDs, no wall-clock, no path dependence. Same input ⇒ same memory state.
- **Dedup** — re-ingesting unchanged bytes is a no-op.
- **Edit** — a changed file re-chunks only what changed; unchanged chunk hashes stay stable; the prior version (chunks + vectors + metadata) is purged.
- **Delete** — removal cleans chunks, vectors, and metadata together.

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
| Temporal + relational retrieval signals | ✅ both built; relational off by default ([status](#status)) |
| Works fully offline | ✅ with a local model |
| Consent-gated ambient capture | ✅ |

## Contributing

Issues and PRs welcome. Start with:

```bash
pip install -e ".[dev]" && pytest tests/ -q
```

Hard constraints for any change: local-first (no required cloud dependency), deterministic ingestion (same input ⇒ same chunk hashes), and consent-gating for any ambient capture path. See `tests/test_chunk_determinism.py` for the invariants that must hold.

## License

MIT © 2026 Maddy
