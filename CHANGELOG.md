# Changelog

All notable changes to UPII are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).
Versions remain `0.x` until signed installers ship as `v1.0.0`.

> **Note on `scripts/demo/*.sh`.** Entries below refer to the demo
> scripts. Those are internal recording tooling and are **not distributed** with this
> repository. Every number they produced is reproducible from the public entry points
> instead: the scripts in [`scripts/bench/`](scripts/bench/) and [`eval/`](eval/README.md).
> The historical entries are left unedited as a record of what changed when.

## [Unreleased]

## [0.11.0] - 2027-01-02

### Breaking changes and upgrade steps

- **No stand-in answers.** When local generation fails because Ollama or its model is unavailable, `upii ask` and `upii write` exit 1 with setup guidance. Python callers of `LocalLLM.generate` and `LocalLLM.answer` should handle `ModelUnavailableError` in place of simulated replies. HTTP `POST /ask` returns 503 `local_model_unavailable` on that failure even with `local_only: false` when the configured provider is local. With `local_only: false` a configured remote provider can still answer. Use `upii ask --no-answer` or HTTP `no_answer: true` for retrieval alone. The overlay and the MCP server find Ollama again once it is started, with no restart.
- **Re-index existing data.** To refresh dates for unchanged files in an existing index, run `upii ingest ./notes --recursive --force` from your memory folder, replacing `./notes` with the original source directory. Ordinary ingestion skips unchanged files. Old vector rows retain ingest timestamps until rebuilt. Indexes built before this change store the ingest time, and older rows may carry a timezone offset, so the recency signal only reflects document dates after the documents are ingested again.
- **Ambient sources.** `upii sources list` replaces Running with Paths and drops the simulated browser source. The simulated calendar source becomes a real file connector. Existing consent settings persist. Check `upii sources list` before capture and run `upii sources disable calendar` to revoke earlier consent.

### Added

- Consent-gated mail and calendar connectors. On a new setup, `email` and `calendar` are disabled. Run `upii sources list`, then `upii sources enable <name> --path <path>` to save consent and paths in `sources.yaml`. Run `upii sources capture` to stage new messages from local `.mbox` and `.eml` files and events from `.ics` files. Staged items remain outside search until approved in `upii inbox`. The audit log records enable and disable actions and the file paths of new captures. `upii sources disable <name>` stops further capture. See [the connector demo](docs/demo_ambient_connectors.md).

- Ingest Word, Excel and PowerPoint files (`.docx`, `.xlsx`, `.pptx`). Install the parsers
  with `pip install "upii[office]"` (python-docx, openpyxl, python-pptx; all local, no
  network).
  - `.docx`: paragraphs, headings (as Markdown headings) and tables, in document order.
    A table nested in a table cell is kept in its cell as `[table: a, b / c, d]`.
  - `.xlsx`: every sheet, with its name, its header row and each row as `column: value`
    pairs. Formula cells give the value Excel last calculated, not the formula; a formula
    that was never calculated reads as empty. The `_xHHHH_` escapes that Excel and
    XlsxWriter write are decoded once, in each formatted part of a cell on its own and
    in a formula's saved text result as one part:
    only `_x005F_` (an escaped underscore), `_x0009_` (tab), `_x000A_` and `_x000D_`
    (line breaks). Every other `_xHHHH_` is kept as written, and a cell that decoding
    would leave empty keeps its saved text. Known limits, which come from the file and
    not from UPII: openpyxl saves a typed code such as `A_x000D_B` without marking it,
    exactly like a line break, so it reads as "A B"; a formula's saved text result
    written by XlsxWriter 3.3.7 or older is not marked either and reads the same way.
    XlsxWriter escapes the text of a formatted (rich text) cell twice, so a line break
    or a code inside such a cell can show as a code, for example `North_x000D_ South`.
    A chart tab without a chart no longer stops the workbook from being read.
  - `.pptx`: slide titles, text, tables and speaker notes. A line break inside a
    paragraph (Shift+Enter) keeps the words on either side apart. A slide whose only
    text is its title and speaker notes is cited as the slide as well as its notes.
  - Every chunk of a spreadsheet or slide deck starts with a line naming each location
    its text comes from, such as `[Sheet Budget, rows 2-5]` or `[Slide 3] [Slide 3 notes]`.
    A chunk retrieved on its own, including a short last chunk or one that ends inside
    the next row or slide, is cited with the right sheet and row or slide. Each row and
    slide line also carries its location tag at both ends, and lines longer than half a
    chunk are split (between cells first), so the text itself names every full chunk's
    location. Other files are chunked exactly as before.
  - Sheet names are kept exactly in the stored text, so `A  B` and `A B` stay different.
    Empty sheets and empty slides add no text. Word files are cited by file name (they
    have no fixed page numbers); a vertically merged Word table cell is written once.
  - Every row and column of a sheet is read, even when the sheet's `<dimension>` element
    gives a smaller range.
- A corrupt, truncated or non-Office file with an Office extension, a password-protected
  Office file, and a legacy, macro-enabled or binary Office file (`.doc`, `.xls`, `.ppt`,
  `.docm`, `.xlsm`, `.pptm`, `.xlsb`) now gets a per-file message on the console naming
  the problem instead of being skipped silently. The rest of the folder still ingests.
  `LocalLoader.errors` lists these files. Office lock files (`~$name.docx`) are skipped.
- A damaged `.xlsx` or `.pptx` is rejected with a per-file message naming the sheet or
  slide, instead of being ingested with data lost or cited under the wrong name. Every
  link from the workbook to a sheet, from the presentation to a slide and from a slide
  to its speaker notes must lead to a part that exists in the file, is of the right
  kind, holds XML the parser can read and is not linked twice. A link to a speaker
  notes page must be labelled as a notes link, a notes page that links back to a slide
  must link back to its own slide, and no two sheets may share a name. Nothing from a
  rejected file is indexed. A file saved in the Strict Open XML format, which upii
  cannot read, is refused with a message saying so.
- A `location_tags` key in a Markdown or text file's front matter no longer changes how
  the file is chunked; only Office extraction turns on the location header.
- Answers carry a deterministic check of their own sources. `POST /ask` and the MCP tool
  `upii_ask` return a `verification` result, and `upii ask` prints "Sources matched" or "Sources
  not matched" from it, with any invented citation numbers that were removed. No extra model
  call. The check compares words and does not prove a claim: sources match when every sentence
  shares enough words with the passages it cites and the quotations found in it are there too.
  Sentences in every script count, with or without spaces between words. The field is called
  `verified`. Known gaps are listed in `docs/demo_attributed_synthesis.md`. Citation
  numbers with no such source are removed from the answer text, and lists such as `[1, 2]` become
  `[1][2]`.
- `min_similarity` per request on the CLI, HTTP API and MCP, and `UPII_RAG_MIN_SIMILARITY`, to
  answer "not found" when the best passage is not close enough.
- `eval/run_attributed_synthesis_eval.py`, a local evaluation of citations, groundedness and
  abstention. It stops without a report if the local model is missing. See
  `docs/demo_attributed_synthesis.md`.

### Changed

- Licence: UPII is now under AGPL-3.0, with a commercial licence available from DataFrontier.
  Releases up to and including 0.10.1, and code published before this change, stay available
  under MIT.
- Release builds. `release.yml` builds on pinned runners (`macos-15` Apple Silicon, `windows-2022`,
  `ubuntu-22.04`) with `PYTHONHASHSEED=0` and `SOURCE_DATE_EPOCH` set to the commit time. Each binary
  is named `upii-<version>-<os>-<arch>[.exe]`, so the macOS and Linux files no longer collide as one
  `upii` release asset, and comes with a SHA-256 and a `BUILD_MANIFEST.txt`. A tag push publishes the
  binaries, the manifests and one checked `SHA256SUMS`; pull-request and manual runs stop after the
  build, a manual run started from a tag included. A tag that does not match the package version
  stops the build. `scripts/build.sh` and `scripts/build.bat` build from `upii.spec` and run `upii doctor` in a
  clean folder. `docs/packaging_and_release.md` covers the pipeline, checking downloads and the
  manual signing steps. No signing runs in CI, there is no Intel macOS build, and dependency versions
  are recorded but not locked.
- `upii_ask` (MCP) refuses a `min_similarity` outside 0 to 1, as the HTTP API does.
- Retrieval fusion (D-1): the relational signal is enabled by default at weight 0.15
  (previously 0), and the temporal weight is 0.10 (previously 0.25). Relational scores are
  IDF-weighted and summed across the entities named in the query; entities present in more
  than 15% of chunks are ignored. Chunk recency uses the document date (frontmatter `date`,
  otherwise the file modification time) instead of the ingest time.
- Document timestamps are stored as naive UTC. Frontmatter dates with a timezone
  (`2026-12-20T10:00:00Z`, `2026-12-21T10:00:00+05:30`) no longer make retrieval fail.
- Added the `eval/fusion/` benchmark (198 synthetic documents, 120 queries, 40 dev /
  80 held-out test) and `eval/run_fusion_eval.py`. Recency in that eval is scored against
  the benchmark anchor date (2026-12-30), so its results do not drift over time.

### Fixed

- The Linux binary bundles the CPU build of PyTorch. With the CUDA libraries it was about 3 GB, over
  GitHub's 2 GiB limit for a release file, which stopped the v0.10.1 GitHub release. The build now
  fails early if any binary reaches that size.
- The standalone binary printed `No such option: -B` and a `resource_tracker` warning during
  `upii ingest` and `upii search`: Python's helper process started the binary again as if it were
  Python. `upii.spec` now builds from `scripts/release/upii_binary.py`, which handles that case
  first. The release build also runs `ingest` and `search` with the new binary and stops on either
  message.
- Editing a file so that its content matches another stored file no longer leaves the
  file's old text in memory. Ingesting such a file again also clears old text left by
  earlier versions.
- Removing or editing one of several files with identical content no longer removes that
  content from memory while another copy still holds the same bytes on disk, within the
  limits below. Each copy is recorded with its own path, file type and first ingest time.
  Listings and filters (for example MCP source filters) use the recorded path and type of
  the stored document until a path is released; a copy that then takes over is listed
  and filtered with its own type.
  A path is released, and the other copies are checked on disk, only when a file lets go
  of its content: when it is ingested again with different content, or removed with
  `remove_document(path=...)` from Python. Ingesting unchanged files, and deleting a file
  on disk, do not run the check. `remove_document(content_hash=...)` removes that content
  for every path without checking the disk.
  At the check, a copy is dropped when it can be read and is not a regular file or holds
  other bytes, or when it is not found and its folder can be listed. If the file cannot be
  read, or it is not found and its folder cannot be listed or is missing (a permission
  error, a renamed or deleted folder), the copy is kept and a warning is logged, so a copy
  whose whole folder was deleted stays searchable until it is removed. Connector items
  (email messages, calendar events) are not files and are kept without a check or a
  warning. Copies ingested before this change are recorded the next time they are
  ingested. When a store without the table is first opened, one row is recorded per
  stored path, with the file type the earlier version stored, in the same transaction
  that creates the table.
  Known limits: a file that cannot be reached is not always told apart from a deleted
  one, and is then dropped with its text and its tasks, including completed ones. This
  happens when a file was replaced, after it was ingested, by a link into a folder that
  is now offline, and when a drive is disconnected but leaves its empty mount folder
  behind. The files on disk are not touched; ingesting the file again brings its text
  back, but not the completed state of its tasks. A deleted file whose name contains `#`
  (for example `b#1.txt`) is taken for a connector item and stays searchable, with no
  warning. Removing a symbolic link can leave the file it pointed to listed with the
  link's file type. Wrong file types recorded by a forced ingest on an earlier version
  are carried over when the store is upgraded.
- An ingest that stops before its vectors are written (full disk, killed process) is
  completed by ingesting the same files again with the same chunk settings; it used to
  be skipped and stay missing from search. Tasks the user already has, including
  completed ones, are kept, and extracting the same text again (a repair or a forced
  ingest) no longer adds the same task twice. Not repaired automatically: a vector
  write that partly succeeded, an interrupted delete, a forced ingest of identical files
  in one batch, a change of chunk settings, and two processes writing at once. Only
  documents marked as unfinished by this version are repaired: documents left unindexed
  by earlier versions are not detected.

## [0.10.1] - 2026-12-26

### Docs

- README (PyPI project page): add **Why we built UPII**, **How UPII is different from RAG**,
  and **How UPII helps AI agents run with better memory**. Point relative links at GitHub so
  they resolve on PyPI, and replace the mermaid diagram with a short numbered flow.
  `pip install upii` now matches this release.

## [0.10.0] - 2026-12-25

### Added

- `bench/memory`: the pre-registered dev/test split and threshold tuning. LoCoMo conversations 0-2
  are dev and 3-9 are test; a run covers one side only (test by default), and its summary, report
  and tables say which. The tuned upii row runs on test only, and `tables.py` refuses it in a dev
  table; the pre-flight slice stays on dev and is labelled "not reported". New `tune.py` chooses
  the upii threshold on dev with retrieval only (no answerer, judge or paid call): evidence-hit rate
  and memory tokens per candidate and budget, the highest threshold within one percentage point of
  "no threshold" at the 4,000-token budget, and a tuning log. `run.py` and `tune.py` refuse to
  start when `src/` or `bench/memory/` has uncommitted or untracked changes. METHOD.md describes
  the context budgets, the Mem0 cell at cutoff 30, latency, result tables, the pre-flight slice,
  the split, the tuning protocol, self-judging and contamination.
- `bench/memory`: Mem0 extraction on OpenAI `gpt-4o-mini` (`--mem0-llm-url openai`), the model
  the Mem0 paper used, with the Mem0 paper's temperature 0 and mem0ai's defaults where the paper is
  silent. The full Mem0 configuration and the source of each setting are recorded in the run
  summary (`mem0_config`). The spend guard now counts and caps Mem0's own extraction calls, shown on
  their own in `spend.json`, so `--untracked-spend-usd` is no longer needed for them. Default caps
  are per backend: US$24 for `mem0_oss`, US$15 for the others. Local Ollama stays the default.
  LongMemEval refuses every OpenAI endpoint (only LoCoMo text goes to OpenAI). The run refuses to
  start with `OPENROUTER_API_KEY` set, which would reroute mem0's calls. A run started with
  `--resume` is marked `resumed` in `summary.json` and in `REPORT.md`, and keeps every spend cap it
  was started with in `cap_history` instead of overwriting the earlier cap. METHOD.md states that
  Mem0 runs on mem0ai 2.2.1, not the v0.1.100 evaluation code released with the paper, and marks
  which settings were checked and which are library defaults. Offline tests only; no paid
  calls (T-091).
- `bench/memory`: context budgets instead of item cutoffs. Every backend except full history is
  answered at token budgets of the memory block (1,000, 2,000, 4,000 and 8,000 tokens, headline
  4,000), counted with one tokenizer (`o200k_base`, `tiktoken` pinned in
  `bench/memory/requirements.txt`) for every backend: results are taken in rank order until the
  first one that does not fit, then the harness sorts them by date. `mem0_oss` also answers at the
  harness's original item cutoff (`--mem0-original-cutoff`, required, recorded in the run summary).
  upii runs as "no threshold", "shipped (0.20)" (headline budget only) or "tuned"
  (`--upii-row`). A `no_context` backend returns no memories. Latency: the upii store is built
  before timing; retrieval time per question, answer-call time per call and load average at the
  start and end are recorded, with retrieval p50/p95 in the report. `bench/memory/tables.py` writes
  the result tables (every configuration and cell, every category, both judges for LoCoMo, tokens
  per answer, retrieval time, bootstrap intervals, a link to each report) and refuses to write
  them if any cell is missing. `run.py --slice` runs one conversation for every configuration under
  one spend cap and prints the spend per configuration. `regrade.py` writes one folder per cell.
  `--cutoffs` is removed.
- Email connector (T-016): `.eml` parsing (`parse_eml`), and minimisation of sensitive fields in
  email bodies before they are returned. Passport, national ID and Aadhaar values are redacted,
  including `#` separators and dash-separated values (the label is kept). Card numbers are redacted: an unbroken 13-19 digit run always, a number
  grouped with spaces or dashes (4-4-4-4, Amex 4-6-5) only when it passes the Luhn check.
  International (`+CC`) and 7-digit phone numbers are redacted; a number right after a reference
  label (invoice, order, version, ID, room, ISBN, account no, part number, ZIP, ZIP+4, ref,
  ticket, PO) is kept. Email
  addresses and URLs in the body are redacted.
- Calendar connector (T-016): parsed events can be sent to `staging.db` (the approval inbox)
  instead of `upii.db`. Since T-098 this is the default; see Changed.
- Synthetic connector fixtures under `tests/fixtures/ambient/` (Apple/Google/Outlook-style `.ics`,
  `.mbox`, `.eml`) and connector tests (T-016).
- Local usage metrics (T-037): `MetricsCollector.track_latency(action, ms)` and
  `track_error(category)` store latency samples and error counts in upii.db (`metrics_latency`,
  `metrics_errors`, created on first write). Action and category labels must be short lowercase
  tokens (up to 32 of `a-z 0-9 _ . -`); anything else (paths, emails, URLs, chunk ids) is dropped
  and the rejected text is not logged. Latencies that are NaN, infinite or negative are dropped.
  Nothing calls them yet; recording latency and errors in `upii search` / `upii ask` is a follow-up.
- Typed API responses (T-056): every endpoint of the local HTTP API declares a response model
  (`HealthResponse`, `IngestResponse`, `IngestAccepted` for the 202 background reply, `IngestJob`,
  `InboxResponse`, `ApproveResponse`, `RejectResponse`, `SearchResponse`, `AskResponse` with
  `Usage`, `SourcesResponse`, `AuditResponse`), so the OpenAPI schema now describes what each
  endpoint returns instead of `{}`. Response bodies are unchanged: keys that are only sometimes
  present stay absent, and the models refuse unknown keys. `docs/api.md` describes every field
  and which ones can carry file paths, memory content or exception text. Tests check that each
  endpoint's real response validates against its model and that the typed body equals the
  handler's raw output. `/audit` `details` is typed as any JSON value, so a stored `null` or
  list is returned as before. Every 422 is declared as the real error body
  (`ErrorBody`: `error` and `detail`, both strings) instead of FastAPI's
  `HTTPValidationError`; other error statuses are not declared yet. A response that fails its own model
  returns a generic 500 `internal_error` that names field locations only, and the server log
  gets one line with those locations; neither carries the failing values (passages, paths).
- `bench/token_savings.py` (T-006): counts the prompt tokens an answer model receives for a fixed
  question set over `demo_dataset/`, three ways through the same prompt template
  (`LocalLLM._answer_prompt`): the whole corpus, the full documents behind UPII's retrieved
  passages, and the passages `upii ask` sends. A not-found question sends nothing. Counter:
  chars/4 by default (deterministic, no model), or `--tokens ollama --model NAME` for the local
  model's own prompt count. Ingests into a temporary memory folder with default settings and
  restores the caller's settings. One command: `python bench/token_savings.py`; the report goes to
  `bench/results/` (gitignored) and prints the corpus size next to every ratio. No results are
  committed. Tests in `tests/test_token_savings.py`.
- `upii ask` reuses a running `upii serve` for the same memory folder (T-055), so it does not load
  the ML libraries again. `upii serve` writes `.upii_serve.json` (mode 0600) into the memory folder
  with its pid, port, a random per-start `instance` and a fingerprint of its effective settings,
  and removes it when stopped with Ctrl+C or SIGTERM (a `kill -9` leaves it behind; ask then
  answers in-process). `upii ask` uses the server only when the pid is alive, the settings
  fingerprint matches its own (config file, `UPII_LLM_PROVIDER`, `OLLAMA_HOST`, store paths), and
  `GET /health` on 127.0.0.1 (or ::1) returns the same `instance` within 0.5 s. It only ever
  connects over loopback. Output is the same as in-process, plus a dim "Using the running UPII
  API" line. `--debug` and `--w-*` always answer in-process; if the server fails mid-answer, ask
  says so and answers in-process. `UPII_ASK_REUSE=0` turns reuse off.
- `GET /health` returns an additive `instance` field: the random per-start value of that
  `upii serve` (null when the app is built without one). Nothing else in the API changes.
- Tokens and latency per answer (T-005). Every answer that calls the model reports `usage`:
  `input_tokens`, `output_tokens`, `latency_ms`, `model` and `estimated`. Counts come from the model
  response (Ollama `prompt_eval_count` / `eval_count`, Gemini `usageMetadata`); when the response has
  none (mock mode, an error reply) they are estimated at about 4 characters per token and
  `estimated` is true. `usage` is null when no model was called (no passage reached
  `rag_min_similarity`, or `no_answer`). HTTP `/ask` (contract change: adds `usage`), MCP `upii_ask`
  and the overlay return it; `upii ask` prints a `Tokens: N in, M out · S s` line. HTTP `/ask` writes
  the same counts, latency and model name to the audit log, never question or answer text.
  `LocalLLM.generate()` still returns plain text.
- `bench/memory/` (T-007): a memory benchmark harness for LoCoMo and LongMemEval. It pins Mem0's
  memory-benchmarks harness by commit and both datasets by commit and SHA-256 (`HARNESS.lock`,
  `fetch.py`), and runs the harness's own prompts, judge and metrics on four backends: full history,
  plain vector search, Mem0 open source (in process, local models, telemetry off) and upii. Local
  models by default; every report records the model build digests and served context. A failed model
  call stops the run instead of being scored WRONG, and prompts that would not fit the served context
  are refused. Paid endpoints run under a spend guard (tokens priced at list prices, running estimate
  per question, stop at `--max-spend-usd`, default US$15). Every report gives the prompt tokens per
  answer beside accuracy. `regrade.py` re-grades saved answers with the Mem0 paper's original judge
  prompt and draws fixed samples of gradings for hand-checking. Run output is not committed. Own
  venv and requirements; not an upii dependency. Method draft in `bench/memory/METHOD.md`; offline
  tests in `bench/memory/tests/`. README gains a short "Memory benchmark (draft)" section (no
  scores).
- `demo_dataset/` grows from 4 to 42 files (T-060): 38 synthetic documents for one invented company
  (meeting notes, project briefs, policies, finance, support, engineering, personal notes) in
  subfolders, so a demo shows retrieval choosing among many sources. No real people or companies.
  The 4 original files are unchanged. Not part of `eval/`.
- Overlay answer line (T-058): "Smritium · answered on this device" with "Model: <name>, running
  locally. Nothing left this Mac." under it, or "Smritium · answered via <provider> (remote)" without
  that claim. Ollama counts as on this device only when its host (OLLAMA_HOST) is this machine;
  otherwise it is worded as remote. The name comes from the new `display_brand` setting (default
  "Smritium"). The package, the CLI, `upii ask` and the API `model` field are unchanged.
- `scripts/bench/ask_startup.py` (T-050): times `upii ask` as a new process and, in one
  process, each step (imports, embedding model load, search, answer), plus questions asked in a
  process that stays running. Run it from the memory folder. It only measures.
- `src/upii/analysis/model_cache.py` (T-043): pure-fs ``model_is_cached`` extracted so that
  both doctor and embeddings share one implementation without importing ML libraries.

- `upii overlay` starts the desktop overlay (T-047). The `overlay` extra now declares
  `pywebview` (on macOS it brings in pyobjc) next to `pynput`, so `pip install "upii[overlay]"`
  is enough. Without the extra, the command says which package is missing and how to install it.
  On macOS it also explains the Accessibility permission the Cmd+Shift+K hotkey needs. The
  README documents it.
- `docs/demo_runbook.md` (T-044): a step-by-step demo of `upii ask` and the overlay on real
  files: ingest, answer with sources, not found, Wi-Fi off, overlay. It runs from a fresh source
  venv with `upii doctor` passing. No scripted output and no benchmark numbers.

- `upii doctor` now includes an **embedding** check (READY when the model is not yet
  loaded, OK when cached on disk, WARN when the embedding model file is missing — the
  first ingest will download it). Never downloads or imports sentence-transformers.
- Fix remediation hints after every WARN / FAIL line in `upii doctor` output.
  A summary line (`doctor: PASS` or `doctor: FAIL (n checks)`) is printed at the end.
  The CLI exits with code 1 when any check FAILs, 0 otherwise.
- `scripts/release/smoke_install_check.sh <wheel>` — smoke-test a wheel on a fresh
  install in an empty directory with HF_HUB_OFFLINE=1; exits non-zero if doctor fails.
- `upii doctor` staging integrity check (T-103): flags pending non-delete inbox events
  that have no matching `staging_docs` row as orphaned, returns a remediation hint;
  preserves T-043 — no sentence_transformers, huggingface_hub or torch imported.
- Vector store `run_maintenance()` (T-082): LanceDB compaction and old-version cleanup.
  Default keeps a 5-minute grace period so in-progress reads can finish; `offline=True`
  removes every old version at once. `scripts/bench/scale_check.py` uses batched ingest.
- First labelled citation question set: `eval/citation/questions.yaml` (T-021).

### Changed

- `upii serve` refuses to start without `UPII_API_KEY` when it would be reachable from other
  machines: when the bind address is not loopback (for example `--host 0.0.0.0` or a LAN
  address), or when `UPII_ALLOWED_HOSTS` lists a name that is not loopback. It prints why and
  exits with code 1 before loading anything or binding the port. It used to print a warning and
  serve. Loopback binds without a key, and every setup with a key, start as before.
  `create_app()` raises `RuntimeError` in the same allowed-hosts case, for code that embeds the
  app. Loopback means `localhost`, 127.0.0.0/8 and `::1`.
- HTTP API `/ask`: `model.location` shows the Ollama address (`remote(<url>)`) only to callers
  connecting from a loopback address; other callers get `remote`. The caller is the connection's
  peer address, not the `Host` header. `local` and the Gemini `remote` value are unchanged, and
  so are `upii ask`, the MCP server and the overlay.
- HTTP API audit trail: an audited question or ingest path is now recorded as
  `query_hmac_sha256`, an HMAC-SHA256 with a key kept per install, in place of the plain
  `query_sha256`, so short or guessable questions cannot be confirmed by hashing guesses. The key
  is 32 random bytes in `.upii_audit_key` beside `.upii_serve.json` in the memory folder, created
  on first use with mode 0600 (on Windows the file inherits the folder's permissions). Keep it
  out of backups you share. If the key cannot be created or read, the row carries no hash at all.
  Audit rows written before this version keep their `query_sha256` and are not rewritten; values
  from different installs, or from before and after this change, cannot be compared.
- File watcher: a failed scan writes the fixed audit text "Watcher scan failed. (ref: <8 hex>)"
  and logs the exception locally with the same ref; the audit row used to hold the exception
  text. `/audit` serves older watcher error rows as "Watcher scan failed."; the stored rows and
  `upii audit` are unchanged.
- HTTP API (`upii serve`): error responses no longer carry exception text, paths or hostnames.
  Every error `detail` is a fixed message ending "(ref: <8 hex>)", and the exception is written to
  the local log (`upii.log` in the folder `upii` was started from, and stderr) with
  `logger.exception` and the same ref. This covers the API error handlers (including 401, 404,
  405 and 422, whose field list moves to the log), background ingest job errors, ingest
  `files[].error`, and /health: the sqlite, vector_db, disk, model, ingestion and staging
  failures, the model-not-found warning and the staging orphaned-events warning (which no longer
  lists event ids or file paths) now give a fixed message plus ref, the warning no longer lists the
  Ollama models, and the remote model OK line drops "llm_provider=remote". `path_not_found` and
  `no_supported_files` no longer echo the path; `job_not_found` and `event_not_found` no longer
  echo the id; `local_model_unavailable` no longer names the model. The response-model mismatch
  error keeps its sanitized field locations and gains a ref. Response shapes are unchanged.
  `upii doctor` keeps its full text. `upii ask`, when it reuses a running server, prints the
  whole error detail including the ref.

- **Behaviour change.** Rejecting an inbox item purges what it staged (T-018). `upii inbox
  --reject` and `POST /inbox/{id}/reject` clear the staged text and its metadata (calendar title,
  times and attendees, file frontmatter) in `staging.db`, and zero the freed bytes. The event,
  the staging row (path, content hash, status) and the audit log are kept; of the metadata only
  `source_type` is kept, for provenance. Rejecting an already rejected item purges it again,
  which clears items rejected before this change. `upii inbox` has a Source column: `fs` for a
  file capture, `calendar` for a calendar capture, `-` for a deletion or an event with no staged
  content.

- **Behaviour change.** Calendar connector events are staged for approval by default (T-098).
  `CalendarConnector()` writes parsed events to `staging.db` and the approval inbox, not to
  `upii.db`. This replaces the direct write to `upii.db` described in the 0.8.1 notes. Approving
  one (`upii inbox`, `POST /inbox/{id}/approve`) writes it to `calendar_events`, where time-based
  ranking reads it, and indexes it as searchable text, one document per event. The approved row is
  exactly the row a direct write of the same event gives: attendees are staged as a list, and an
  event with no end time is not given one (it stores no row, as with a direct write).
  Approving twice, or staging the same file again, adds no duplicate.
  Rejecting one writes nothing to `upii.db` or the vector store. To write events directly to
  `upii.db` without the inbox, pass `CalendarConnector(direct_write=True)`. `staging_mode` is a
  deprecated alias: `staging_mode=True` behaves like the default, and `staging_mode=False` raises
  `ValueError`. Events already in `upii.db` are kept; there is no migration.
- Calendar connector parsing (T-016): RFC 5545 line unfolding, `TZID` and `VALUE=DATE` dates,
  `ATTENDEE` with `CN` and `mailto`, and `VFREEBUSY` blocks skipped. Parsed events and staged content
  keep only `SUMMARY`, `DTSTART`, `DTEND` and `ATTENDEE` (plus the `UID` and `TZID` ids);
  `LOCATION`, `DESCRIPTION` and `ATTACH` are not kept.
- `upii metrics export` (T-037) writes an anonymised summary `{"daily", "latency", "errors"}`:
  daily rows carry only `date`, `queries`, `explicit_ingest`, `passive_ingest`, `total_docs` and
  `db_size_mb`; latency is `{p50, p95, count}` per action; errors are counts per category. No
  paths, query text, chunk ids or content. Previously it dumped the raw `daily_metrics` rows. In a
  folder with no upii.db, `upii metrics export` now writes an empty summary instead of failing,
  and does not create upii.db.

- README brought in line with current behaviour (T-067). The opening example and Quickstart use the
  sample corpus in `demo_dataset/`, with output copied from a real `upii ask` run ("Answered by",
  token line, "Sources used" with file and passage). "Every answer is cited" is reworded: sources are
  listed when the answer cites them, otherwise the closest passage is shown and labelled as not
  cited, and a not-found answer is never filled from general knowledge. The retrieval figure is
  removed; the link to `eval/README.md` stays so it can be reproduced. Install from source comes
  first (real clone URL, `python3.12`), with a note that the PyPI release is older. New: a real
  `## Status` heading (the `#status` links were broken), an MCP server section linking
  `docs/mcp_setup.md`, overlay Escape / `--debug` / on-device answer line, and a link to
  `docs/demo_runbook.md`. The device wording now says the corpus stays local unless a remote
  answer model is chosen; the hash claim drops its percentage; the no-Ollama fallback is
  described as a labelled mock; the comparison table keeps only the UPII column.
- A model that declines in its own words and then confirms with `NOT_FOUND` is reported as not
  found (T-063). When the single re-ask for an uncited answer (T-062) replies with the
  `NOT_FOUND` token, or an uncited `NOT FOUND` / `NOT-FOUND` / `NOTFOUND`, the answer is now
  `found: false` with no sources, on HTTP `/ask`, MCP `upii_ask`, `upii ask` and the overlay.
  Before, it fell back to the first answer (`found: true`, nothing cited). `usage` covers both
  calls. Same field and type; the value changes for these answers. The answer prompt also says
  the whole reply must be exactly `NOT_FOUND`, with no explanation or apology, when the context
  lacks the answer.
- An answer that cites nothing is asked once more (T-062). When the model returns a found answer
  with no [n] citation, `LocalLLM.answer()` asks again with a stricter instruction to cite. The
  second answer is kept only if it cites at least one source and every [n] in it was in the
  context; otherwise the first answer is kept and `upii ask` and the overlay show the closest
  passage, labelled as not cited, as before. Never more than one re-ask. Abstentions, cited
  answers, mock replies and provider errors (Gemini errors, connection failures) are not
  re-asked. When a re-ask runs, `usage` is the total of both calls. The switch is the module
  constant `REASK_UNCITED` (a config setting is a follow-up).
- `upii ask` / `model_info()` report a non-loopback Ollama host as `remote(<host>)`
  instead of `local`. Loopback hosts (`localhost`, `127.0.0.0/8`, `::1`) and an
  unspecified bind (`0.0.0.0`, `::`) stay `local`. A scheme and port in `OLLAMA_HOST`
  are parsed (T-059).

### Removed

- `MetricsCollector.export_all()` (T-037): replaced by `export_anonymized()`.
- The headline-numbers index under `docs/`, and the README section listing planned work. `.gitignore` no longer
  names internal files; it keeps neutral patterns only.

- The `upii demo` command (`investor`, `customer`, and `seed` modes). These printed scripted
  sales pitches or injected fake entities instead of going through the ingestion pipeline.
  They must never be used as evidence. (T-004)

### Fixed

- **Error responses on all API routes (T-083).** Every endpoint now declares its non-200/422 statuses via FastAPI's ``responses`` parameter (400, 401, 404, 405, 409, 503), and the openapi.json spec is regenerated from ``app.openapi()`` rather than edited by hand. The bare-number audit bug — SQLite NUMERIC affinity returning a raw ``int`` or ``bool`` instead of a JSON string — is fixed: ``/audit`` no longer crashes with 500 when ``details`` holds a bare value; it passes it through as-is. Empty string and invalid JSON text stored as details remain unchanged (returned as ``{}``).
- API: when a response fails its own model (a server bug), the field locations in the 500 body and the log no longer carry values (T-095). A dict key in a location is shown as `<key>` (for example `response.weights.<key>`), including integer dict keys and a key named `response` anywhere but the start. If the location cannot be worked out at all, it is shown as `<location>`, and the one log line says so with no location values and no traceback. The 500 body keeps its shape; `docs/api.md` describes both placeholders.
- Memory benchmark harness: `select_within_budget` in `bench/memory/run.py` now walks the ranked results forward and stops at the first one that does not fit the budget, as METHOD.md describes. It used to bisect, which assumed the memory block's token count only grows as results are added; where it does not, it could choose the wrong number of results (T-095). The `tables.py` refusal tests now check for exit code 2, and a new test checks that several gaps are all listed and no file is written. The `tables.py` docstring now says both full history and no context are unbudgeted.
- Shared chunks: one row per document (T-102). Two documents that contain the same chunk text get the same chunk id, and SQLite kept a single row for it, owned by the document ingested last. Deleting or editing that document removed text the other document still contained, and left SQLite and the vector store disagreeing. Chunk rows are now keyed by (chunk_id, doc_id), so each document keeps its own row and position, and a delete or edit removes only that document's rows. Also:
  - The document cited for a shared chunk no longer depends on vector row order: it is the earliest ingested document that holds the chunk, then the lowest doc_id. For a chunk with no SQLite row (a store not yet repaired), it is the lowest doc_id among the vector hits.
  - Many copies of one chunk (one vector row per document holding it) no longer fill the search pool and crowd out other results: the vector search now returns distinct chunks.
  - The per-source chunk counts the MCP server reports now count each document's own chunks; shared chunks were undercounted.
  - **Upgrade, automatic:** the first time upii opens an existing `upii.db`, it rebuilds the `chunks` and `tasks` tables with the new key, in one transaction. Every row is copied and nothing is removed; if anything fails, the transaction rolls back and the database is left as it was. **Back up `upii.db` before upgrading.** There is no automatic copy and no downgrade step. Older upii versions can still open a migrated database.
  - **Upgrade, by hand:** `upii repair-chunks` adds the rows that older stores lost, from the vector store, which always kept one row per document. It reads the vector store without changing it and deletes nothing; running it again adds nothing. Vector rows whose document no longer exists are reported and left alone.
  - Repaired rows have `chunk_index = -1` and empty offsets, because the chunk's position in that document was never stored. -1 means "position unknown", not a position. Re-ingesting the file with `upii ingest --force` restores the real values.
  - No API change. Chunk ids and boundaries are unchanged.

- Consent inbox: a capture could be approved or rejected before its content was staged. The file watcher and the calendar connector wrote the inbox event and its staged content in two separate transactions. Approving in between found no content, marked the item acknowledged and promoted nothing. Rejecting in between let the content arrive afterwards, so a rejected item kept it. Both now write the event and its content in one transaction (`StagingDB.add_event_with_staging_doc`), so the inbox sees both or neither. This was the cause of the intermittent `test_approve_promotes_to_durable` failure ("Expected approved, got no_content"). No API change (T-099).

- Vector store maintenance: `run_maintenance(offline=True)` removes every old version at once, which breaks searches still reading one. It now runs only when no other process has the store open through UPII: every process that opens the store (`upii serve`, the MCP server, the overlay, the watcher, the CLI) holds a lock file in the store folder, offline maintenance refuses (`store_in_use`) while any is held, and `upii serve` does not start if it cannot take its lock. This works wherever `db_path` points and without the discovery file. Not covered: readers in the maintenance process itself, tools that open the LanceDB folder directly, network file systems, and a store folder that is read-only for the account running UPII (opened without a lock; offline maintenance from that account refuses it). The default mode (5-minute grace period) is the one to use while other processes run. See docs/vector_maintenance.md (T-087).

- `upii ask` / `upii search` no longer create a store in an empty folder. A check at the CLI entry point now returns early with a clear message when `upii.db` is absent, instead of letting `SearchEngine()` and `LocalVectorStore()` create files as a side effect (T-053).

- `upii ask` and the overlay no longer show Markdown bold markers: "**15 December 2025**" is shown
  as "15 December 2025" (T-065). Citations are kept; the raw answer from HTTP /ask and MCP is
  unchanged.
- Overlay (T-064): an answer that cites nothing now shows the top-ranked passage under "Closest
  passage (not cited by the model)", as `upii ask` does since T-061, instead of an answer with no
  passage at all. It is never listed as "Sources used" and never shown for a not-found answer.
- `upii ask`: when the model answers without citing a passage, it now shows the passage retrieval
  ranked first, under "Closest passage (not cited by the model)", instead of no source at all (T-061).
  No citation is invented; "Sources used" still lists only what the answer cites.
- The answer model's `NOTFOUND` (no underscore, seen from llama3.2) now counts as not found, like
  `NOT FOUND` and `NOT-FOUND` (T-061). Before, it was printed as an answer.
- Overlay window behaviour (T-048). Escape now hides the window (its handler was a no-op) and
  Cmd+Shift+K shows it again; both share one shown/hidden state. The web inspector is off
  unless you run `upii overlay --debug`. The page's API object exposes only the two methods
  the page calls (`query`, `hide_window`), not the engine objects behind them, which also
  removes the `Error while processing rehydrator.vector_store.db.session` line at launch.
  Sources show a short path (relative to the memory folder, else `folder/file`) on their own
  line with the excerpt below, the excerpt drops Markdown marks, and the window is near-opaque
  with larger text so it reads on a projector.
  After each hide or show the overlay checks the real window and prints a warning if it did
  not follow; `--debug` also prints a line per Escape or hotkey. `tests/test_overlay_gui.py`
  opens a real window on macOS (only with `UPII_GUI_TESTS=1`) and checks that the hotkey and
  Escape really hide and show it.
- `upii ask` / `search` no longer print tqdm progress bars (model loading or batching).
  ``transformers.utils.logging.disable_progress_bar()`` and the ``sentence_transformers``
  package root logger set to WARNING in ``Embedder.get_instance()`` suppress both "Loading weights"
  and "Batches" output. No bars by design (even without ``--debug``).

- `demo_dataset/notes.md` replaced with a realistic sprint note; the placeholder text "Passive thought" no longer gets ingested (T-051).

- The overlay lists only the sources the answer cites, each with its file path and a
  one-line excerpt, and none when the model abstains (T-046). It used to list every
  retrieved passage with only its ranking signal (for example `semantic:1.00+temporal:0.25`),
  including for not-found answers, unlike `upii ask` and MCP. The overlay page now also
  escapes answers and passages instead of inserting them as raw HTML.
- Flaky `tests/test_watcher_advanced.py::test_debounce_and_staging` on Windows CI (T-052): it
  polled for the staged event but then read the audit log at once, and the watcher writes
  the audit row just after the event row. It now polls for the audit row too. Test-only.
- `upii ask` lists each cited source as its file path (relative to the current folder, or
  with `~` for home) plus a one-line excerpt of the passage, instead of a document hash
  (T-045). `--no-answer` shows paths too. The lookup is read-only and falls back to the
  hash for passages with no stored document.

- Uppercase "NOT FOUND" / "NOT-FOUND" variants now correctly abstain when the answer
  cites no source (T-001). The exact ``NOT_FOUND`` token always abstains (unchanged).
  Case-sensitive: lowercase "not found" in a real answer never abstains. A cited variant
  (e.g. "404 NOT FOUND [1]") survives as a hit because the citation proves it is quoting
  a document, not declining to answer. Word boundaries prevent false positives ("THE NOT
  FOUNDATION REPORT", "CANNOT FOUND"). Added a real MCP server test for variant abstention.

- Flaky `tests/test_watcher_advanced.py::test_rename_behavior` (T-012). On a loaded Linux machine
  the capture of the renamed file sometimes had not settled within the test's fixed 0.5 s wait
  (the delete was always recorded). Tests that wait for an event, log row or capture to appear now
  poll for it (up to 10 s); waits before checks that something did not happen stay fixed, and
  exact-count checks still run no earlier than 0.5 s.
  The same fix applies to `tests/test_ambient.py::test_watcher_lifecycle`, which failed the same
  way on Windows CI; it now also stops the watcher in a `finally`, so a failed assert no longer
  leaves the test process hanging until the 6 h job timeout. No change to `src/`.

- `upii doctor` crashed on the Windows console with `UnicodeEncodeError` whenever a check
  printed a fix hint: the hint lines started with "→", which the legacy console (cp1252) cannot
  encode (T-054; found by the new release-build smoke test). The `ask --debug` table had the
  same character. Both now use "->".

- Release builds (T-011). `release.yml` failed on every tag because `requirements.txt` pinned
  `lancedb==0.5.0`, which has no wheels for current Python. `requirements.txt` now installs the
  package from `pyproject.toml` (the single source of dependencies) plus the test and build
  tools, so binaries are built from the versions the test suite runs on. The workflow builds
  macOS, Windows and Linux from `upii.spec`, runs `upii doctor` on each binary in an empty
  folder, and also runs on `workflow_dispatch` and on pull requests that touch the release
  files. Only a pushed `v*` tag creates a GitHub release.

- MCP `upii_ask`: when relevant chunks are found but the configured model is unreachable
  (Ollama not running, or the model is not pulled), the tool returns `found: false` with
  an actionable message naming the model and suggesting `ollama pull`, and
  `model.provider` is `"mock"`. It used to pass through the mock fallback text, which
  could be mistaken for an answer. Response shape is unchanged. A not-found with no hits
  still returns `model: null` (T-105).
- `upii mcp serve` writes its disabled-server refusal and missing-`mcp`-package
  diagnostic to stderr. Those messages used to go to stdout, which is the MCP JSON-RPC
  channel, so a client saw a broken connection with no reason (T-106).

### Docs

- `docs/mcp_setup.md` (T-104): pull the configured answer model (default `llama3.2`);
  use the absolute path to the venv `upii`; Claude Code and Claude Desktop on macOS
  ignore `"cwd"`, so the recommended POSIX config uses `/bin/sh` + `cd` + `exec`;
  audit wording is tool-specific (`upii_search` logs returned chunks, `upii_ask` logs
  chunks sent to the answer model); `upii.log` is written in the folder the client
  starts from.
- `docs/TESTING.md` adds tester steps for the approval inbox (T-057).

## [0.9.1] - 2026-10-29

### Changed

- **The answer model is an explicit setting**, `llm_provider: local | remote` (default
  `local`; `.upii_config.yaml` or `UPII_LLM_PROVIDER`). A `GEMINI_API_KEY` on its own no
  longer switches answers to Gemini anywhere: CLI `ask` and `write`, the MCP server, the
  overlay and the HTTP API all answer with Ollama unless the provider is `remote`.
  `remote` without a key is an error (`ModelError`), not a quiet local fallback.
- Every answer names its model: `upii ask` / `upii write` print `Answered by: …`; MCP
  `upii_ask`, the overlay and HTTP `/ask` return `model` (`name`, `provider`, `location`).
  `upii doctor` reports a remote provider as `OK (remote: …)` or `FAIL` without a key.
- HTTP API: `UPII_API_ALLOW_REMOTE` is replaced by `llm_provider`. `/ask` with
  `local_only: false` uses the configured provider; a remote provider with no key returns
  `503 model_unavailable`. `/health` reports `configured_provider` and `remote.enabled`.
- `LocalLLM(allow_remote=...)` → `LocalLLM(provider=...)`; new `LocalLLM.model_info()`.
- **Answers abstain instead of guessing.** `rag_min_similarity` (defined but never
  applied) now filters, before ranking, every candidate whose *absolute* cosine
  similarity to the question is below it, on all answer paths (CLI `ask`, MCP
  `upii_ask`, overlay, HTTP `/ask`). If none pass, the answer is "Not found in your
  memory" and no model is called. Search and the retrieval eval are unaffected.
- **Default `rag_min_similarity` 0.5 → 0.20.** Applied as-is, 0.5 would have answered
  "not found" on 3 of the 12 labelled eval queries, and on the demo data on the
  scripted "What is blocking Project Firewatch?" (cosine 0.271). On the demo data
  relevant and unrelated questions overlap (~0.20–0.25), so the threshold is a
  conservative pre-filter and the grey zone is left to the model's `NOT_FOUND` flag.
  At 0.20: eval queries 12/12 answer, eval unrelated probes 8/8 abstain, every scripted
  demo question passes (lowest 0.263). New `eval/run_abstention_eval.py` re-runs this
  and fails if any scripted demo question would be refused.
- **"Not found" is a structured flag, not phrase matching.** The prompt asks the model
  to reply `NOT_FOUND` when the context lacks the answer; new `LocalLLM.answer()`
  returns `Answer(text, found, cited)`. Sources are listed only when the answer cites
  them (`[n]`), so a non-answer never shows citations. Replaces the CLI's exact
  "I don't know" substring check. The prompt's "answer generic questions anyway" rule
  is replaced by the abstention rule.
- HTTP `/ask` and MCP `upii_ask` return `found`; their `sources` / `citations` list
  only cited passages. `RankedChunk.similarity` carries the absolute cosine
  (`/ask` `debug: true` shows it).
- **Graph edges store the extractor rule's confidence** instead of a hardcoded 1.0
  (project 0.95, titled person / corporate-suffix org 0.9, given name 0.75, acronym
  org 0.70); the relational signal scores each linked chunk by it, so a chunk reached
  through a surer match ranks above one reached through a weaker one. A chunk linked
  twice keeps the higher confidence, independent of order. Existing memories keep
  1.0 edges until re-ingested with `upii ingest --force`.
  **Measured honestly: no retrieval change on the eval set.** New
  `eval/run_relational_eval.py` sweeps the relational weight with uniform vs rule
  confidences: identical at every weight (Recall@1 0.833 at weight 0; 0.750 at
  0.25–1.0 either way). Each entity is always matched by one rule, so within a
  single-entity query its edges share a confidence and max-normalise to the same
  score; it can only matter for queries naming entities found by different rules.
  The relational weight stays 0.
- **Offline by default once the embedding model is cached.** Importing the embedder
  sets `HF_HUB_OFFLINE=1` and `TRANSFORMERS_OFFLINE=1` when the model is already on
  disk (local folder, or a hub snapshot with `modules.json` + weights under
  `HF_HUB_CACHE` / `HF_HOME` / `SENTENCE_TRANSFORMERS_HOME` / `~/.cache`), so a demo
  never stalls on a Hugging Face metadata check and a machine with no network keeps
  working; previously a dead network made model loading retry and then fail. The
  check is pure filesystem and runs before `huggingface_hub` is imported. An explicit
  value of either variable always wins: `HF_HUB_OFFLINE=0` turns the check back on.
  An uncached model is left online so the first run can download it.

## [0.9.0] - 2026-10-29

### Added

- **Local HTTP API** (out-of-phase, approved for the Sachiva Smriti demo):
  `upii serve --host 127.0.0.1 --port 8765 [--data-dir DIR]` (new module `src/upii/api/`,
  optional extra `pip install "upii[api]"`: FastAPI + uvicorn; the default install is
  unchanged). Endpoints `GET /health`, `POST /ingest` (+ `GET /ingest/jobs/{id}` for
  `"background": true`), `GET /inbox`, `POST /inbox/{id}/approve|reject`, `POST /search`,
  `POST /ask`, `GET /sources`, `GET /audit` call the same in-process code as the CLI;
  nothing shells out. Memory is the folder the server starts in, or `--data-dir`.
  - Binds to localhost by default and accepts only loopback `Host` headers (DNS-rebinding
    guard; extend with `UPII_ALLOWED_HOSTS`). Optional `UPII_API_KEY` → required
    `X-API-Key` header. CORS only for origins in `UPII_ALLOWED_ORIGINS`.
  - `/ask` defaults to `local_only: true`: it never calls a remote model, even with
    `GEMINI_API_KEY` set, and returns `503 local_model_unavailable` instead of silently
    falling back to the mock. Gemini needs both `"local_only": false` from the client
    and `UPII_API_ALLOW_REMOTE=1` on the server; every answer names its model.
  - Every request is appended to the existing audit trail (`audit_logs` in
    `staging.db`, source `api`): endpoint, status, result count and a SHA-256 of the
    query, never the query, document text or key. `GET /audit` pages it newest first.
  - Errors are always `{"error": "<code>", "detail": "<message>"}` with a matching
    status; a missing path is `400 path_not_found`, a path with nothing ingestible
    `422 no_supported_files`.
- `upii.ambient.inbox` — approve/reject logic moved out of the `upii inbox` command so
  the CLI and the API share one implementation (CLI output and behaviour unchanged).
- `LocalLLM(allow_remote=...)` (default `True`, CLI behaviour unchanged);
  `DB.list_documents`; `DB.get_document_by_id` now also returns `content_hash`;
  `StagingDB.get_audit_logs(offset=...)`.
- `tests/test_http_api.py` — 18 tests over real temporary SQLite, LanceDB and staging
  stores (embedder, Ollama and Gemini mocked): health on an empty folder, ingest →
  search/ask with hashes, re-ingest skipped, background job, inbox approve makes a
  capture searchable, reject/conflict paths, API key, CORS, Host guard, `local_only`
  never calling the remote path, `/audit` recording calls by hash only, `--data-dir`.
  `dev` extra gains `fastapi` and `httpx` (for `TestClient`).

### Fixed

- Install: cap `pyarrow<26`. pyarrow 26.0 requires NumPy 2, which conflicts with the existing `numpy<2` pin, so fresh installs and CI failed at import.
- `upii doctor` — a fresh install with nothing ingested now reports cyan `READY` for sqlite, vector_db and ingestion instead of red `FAIL`, and doctor no longer creates an empty `upii.db`; a corrupt or unreadable database still reports `FAIL`.
- `scripts/demo/phase3_demo.sh` — closing text and header comment no longer claim the
  relational signal "has no data source (T1.4)". Since Phase 4 it reads a real graph;
  it ships at weight 0 because enabling it was not net-positive on the retrieval eval.
  The "Next" line now points at relational-signal tuning.
- `pyproject.toml` — pin `mcp>=1.2.0,<2` (optional `mcp` extra and `dev`). mcp 2.0
  removed `mcp.shared.memory.create_connected_server_and_client_session`, which
  `tests/test_mcp_server.py` uses.

### Docs

- Demo walkthrough (kept outside the repository) — re-verified on the recording machine
  (Python 3.12 clean clone at `~/Developer/UPII`): corrected the machine string
  (M5 Max, 18-core CPU, 48 GB), flagged that the committed Phase-1 `REPORT.md` was
  measured on a different machine (10-core M5, 16 GB) and must be re-run or narrated as
  such, added offline env vars (`HF_HUB_OFFLINE` etc.) for a no-egress take, updated
  measured script runtimes and pacing, test count (138 passed), and a Python 3.10–3.12
  clean-clone note.

## [0.8.1] - 2026-08-08

Patch release: **ingesting a mailbox silently destroyed all but the last message.**
Found while surveying the ambient connectors ahead of Phase 6, reproduced against the
real CLI, and fixed with regression cover before any Phase 6 work starts.

### Fixed

- **Mailbox ingest kept only the last message (data loss).** `LocalLoader` mapped every
  message in an `.mbox` to the mbox file's own path, each with its own content hash.
  The incremental-ingest rule in `ingestion/pipeline.py` (reproducibility-audit finding
  F3) reads same-path-different-hash as "this file was edited" and purges the prior
  version — so each message deleted the one before it. A 3-message mailbox left **1**
  document in durable memory while the CLI reported `Processed 3 … Errors 0`.
  Each message now gets its own virtual path, `<mbox>#<message-key>`, keyed on its
  `Message-ID` where present and otherwise on its content hash (stable under
  reordering, unlike an ordinal index). Dedup, edit-replacement and per-message
  attribution now behave as they do for ordinary files.
- **Mail was swept up by directory ingest (consent).** `.mbox` was an accepted
  extension during the recursive walk, so `upii ingest ~/Documents` pulled whole
  mailboxes — full bodies and senders — into durable memory without the user ever
  naming them. A directory ingest now skips mailboxes and logs why; naming the file
  explicitly (`upii ingest inbox.mbox`) still works unchanged.

### Added

- `tests/test_ingest_mbox.py` — 7 regression tests over the real SQLite + LanceDB
  stack: every message survives; per-message virtual paths; re-ingest is a no-op;
  editing one message replaces only that message; missing `Message-ID` still yields
  distinct, reorder-stable keys; a folder ingest yields no mail; naming the mailbox
  explicitly still does. 6 of the 7 fail against 0.8.0. Suite: **126 passed, 1 skipped**.

### Known limitations

- Mail reaching durable memory through an explicit `upii ingest` is **not** yet routed
  through `staging.db` and the approval inbox, and sensitive-field minimisation is not
  yet applied. Both are Phase 6 (ambient connectors) scope. `CalendarConnector.process_file`
  still writes directly to `upii.db`; it has no callers today and is rewired in Phase 6.
- `remove_document(path=<mbox>)` matches paths exactly, so it does not remove the
  messages ingested from that mailbox. Per-message removal works.

### Docs

- Completion report (kept outside the repository). One section per phase
  (Phases 1, 2, 3, 4, 4b) with the committed artifact, the headline number, the version it
  shipped in, and a plain-English summary. Consolidated flag table (F-1…F-10) states
  every internal stretch target that was missed with the honest measured number and the
  conservative baseline it does satisfy — including the Phase 3 fusion-uplift gap
  (0.000 over semantic-only). Appendix A is the
  demo-video recording checklist; Appendix B the regeneration commands; Appendix C a
  version/tag ledger (notes that no `v0.6.0` git tag exists).

## [0.8.0] - 2026-07-28

Phase close: **the MCP bridge is live.** UPII is now a local, consent-gated MCP
server — a standard MCP client (Claude Desktop, Claude Code, Cursor) connects over
stdio and receives cited chunks from a private corpus, 100% on-device.

### Added
- **Local MCP server (`upii mcp serve`).** Exposes UPII's memory to any
  MCP-compatible client (Claude Desktop, Claude Code, Cursor) as three read-only
  tools — `upii_search`, `upii_ask`, `upii_list_sources` — over stdio, in-process
  against the existing retrieval stack. No corpus byte leaves the machine. Built on
  the official `mcp` Python SDK, behind a new optional dependency group:
  `pip install "upii[mcp]"`. New module `src/upii/mcp/` (config, service, server, cli).
- **Consent is first-class.** The server is **off by default** (`upii mcp enable` /
  `disable` / `status`, persisted to a dedicated `mcp.yaml`). Per-tool scopes and an
  `expose_sources` allowlist (distinct from local-CLI visibility) gate every call;
  sources disabled in the ambient registry are invisible; a chunk whose source isn't
  exposed never reaches the client. Every tool call is logged locally to a new
  `mcp_call_log` table (the seed of the egress audit log), surfaced in `upii metrics show`.
- **Docs:** `docs/mcp_setup.md` — one-step client config for Claude Desktop, Claude
  Code, and Cursor, plus the consent model.
- **Demo:** `scripts/demo/phaseM_demo.sh` — one command: ingest → enable → a scripted
  MCP client spawns `upii mcp serve`, calls the tools, and prints the cited chunks it
  received, then shows the local egress audit log. Recordable.
- Tests: `tests/test_mcp_server.py` drives all three tools end-to-end via the MCP
  client SDK against a seeded DB, and covers consent invisibility, determinism
  (same corpus + query ⇒ identical chunk ids), the disabled-tool error path, config
  round-trip, and local call logging.

### Changed
- `Config.load` now ignores unknown top-level keys instead of raising, so adding an
  `mcp:` block to `.upii_config.yaml` (per the setup docs) can't break startup.
- New read-only DB helpers: `get_document_by_id`, `get_source_summary`,
  `log_mcp_call`, `get_mcp_call_log`. The MCP layer never writes to SQLite/LanceDB
  beyond the local call log.

## [0.7.1] - 2026-07-17

Patch: fixes a search-breaking packaging bug in 0.7.0 and turns CI green.

### Fixed
- **`upii search` / `upii ask` crashed on a clean install** with `No module named
  'pandas'`. `LocalVectorStore` used LanceDB's `.to_pandas()`, but pandas was never
  a declared dependency — it was only present locally via `requirements.txt`, so
  every published install without pandas failed on the first query. Rewrote the two
  result paths to use `.to_list()` (dicts), removing pandas as a runtime dependency
  entirely rather than adding a heavy one. Verified with pandas fully blocked.
- **CI is green across the 3.10–3.12 × ubuntu/macos/windows matrix.** Three tests
  passed locally on 3.9 but failed on CI's clean runners:
  - `test_ml` — the pandas bug above (masked locally where pandas was installed);
  - `test_observability` — constructed a real `LocalLLM`, whose `__init__` reached a
    running Ollama; now mocks it, so the test is hermetic;
  - `test_features` (Windows only) — asserted a POSIX path survived
    `os.path.abspath`; now uses a platform-native absolute path.
- **Standalone binary build** (`release.yml` via `build.sh`/`build.bat`) crashed at
  launch with `pkg_resources has no attribute 'NullProvider'`. setuptools 81 removed
  `NullProvider`, which PyInstaller's runtime hook bundles and needs; the build now
  pins `setuptools<81` (as setuptools' own deprecation warning recommends).
- `pypi-publish.yml` setup comment corrected to the pending-publisher flow used for
  a first release.

## [0.7.0] - 2026-07-16

Local knowledge graph: entities are extracted on ingest, the graph is populated and
renderable, and entity extraction is measured on a labelled set.

### Added
- **Local knowledge graph, populated on ingest (T1.4).** `upii ingest` now extracts
  entities from each chunk and writes graph nodes + co-occurrence edges (two entities
  co-occur when they share a chunk). Entity and edge ids are content-addressed, so an
  independent re-ingest of a corpus reproduces the same graph, and re-ingest is a
  no-op. `upii knowledge --graph --out graph.html` renders it as a self-contained,
  offline, interactive HTML (vendored force-directed JS, no network) — nodes coloured
  by type, edges weighted by co-occurrence. On a real corpus the graph is now
  populated (previously it was empty unless you ran `upii demo`).
- **Typed entity extraction** — `EntityExtractor` now emits `PERSON` / `ORG` /
  `PROJECT` (previously only `PROJECT` / `TOPIC`), with the full surface form as the
  name (`Project Omega`, not `Omega`; `Dr. Sivan` with the title). Precision-first,
  dependency-light rules: project triggers, title-cued and known-given-name people,
  corporate-suffix and acronym organisations (with a tech-acronym stop-list).
- **Entity-extraction eval** (`eval/entities/`, `eval/run_entity_eval.py`) — a
  committed 500-document labelled fixture (deterministic generator + gold labels,
  fingerprint-guarded) scoring set-based precision / recall / F1 per type, written
  to `eval/results/entity_REPORT.md`. Current result: **overall precision 1.000**
  (target ≥ 0.80), recall 0.920, F1 0.959. The fixture is deliberately hard —
  acronyms, single/titled names, corporate suffixes, plus adversarial distractors
  (capitalised non-entities, tech acronyms) and a pool of uncommon names the
  rule-based extractor cannot recover, so recall is honestly below 1.0.
  Regenerate with `python eval/run_entity_eval.py --rebuild`.
- `upii ask --no-answer` — retrieval-only mode: runs fusion + `--debug` scoring and
  prints the cited chunks, but skips LLM generation. Output is fully deterministic,
  so `scripts/demo/phase3_demo.sh` is now byte-identical run to run (the generated
  answer was the one stochastic element). Covered by `tests/test_ask_no_answer.py`.

### Changed
- **Relational fusion weight now defaults to 0** (`config.fusion_weight_relational`).
  With the knowledge graph now populated on ingest, the relational signal is live —
  but on the retrieval eval it is not yet net-positive: boosting a chunk that merely
  mentions a query entity (e.g. the product's own name) can displace a better
  semantic hit, so Recall@1 dips 0.833 → 0.750 while Recall@10 holds at 0.958. Rather
  than ship a ranking regression as the default, the weight is 0 until the signal is
  tuned to help; it remains available per query via `upii ask --w-relational`. The
  retrieval eval (`eval/results/REPORT.md`) is unchanged from v0.6.0 as a result.

### Fixed
- Entity extractor: the org-suffix rule no longer swallows a preceding sentence's
  final word across a full stop (`...last Friday. Meridian Systems`), and a
  repeated entity now claims its text span so a bare-name rule cannot re-emit it as
  a separate false positive. Both were found by the new entity eval and are pinned
  by regression tests in `tests/test_entity_extraction.py`.
- Entity extractor: common all-caps document/code markers (`TODO`, `FIXME`,
  `README`, `NOTE`, …) and units/currencies are no longer misread as organisations,
  so the knowledge graph from a real corpus stays clean.

## [0.6.0] - 2026-07-16

Retrieval, knowledge-graph, benchmarking and packaging work on top of `v0.5.0`.
These are feature-level changes, so they release as `v0.6.0` — not as a patch.

### Added
- **Context Rehydrator v2** — multi-signal fusion ranking. Candidate chunks are
  scored on three complementary signals (semantic, temporal, relational) and
  fused into one ranked context window; the fused score and its per-signal
  breakdown are attached to each result rather than ranking on cosine distance
  alone, and surfaced by `upii ask --debug`. **In this release the semantic signal
  is the only one that moves the ranking:** the relational signal is implemented
  and weighted but has no data source — ingestion does not yet extract entities
  (T1.4) — so it contributes 0 on every query; the temporal signal is a per-chunk
  ingest-recency score, which is uniform on a bulk-ingested corpus and so acts as a
  constant offset. Ranking is therefore effectively semantic. See *Known
  limitations*.
- **Knowledge-graph visualization** — `upii knowledge --graph` renders whatever is
  in the local entity graph to a self-contained HTML file (`--out`, default
  `graph.html`). Ingestion does not currently populate the graph, so on a real
  corpus it renders **empty**; only `upii demo` seeds nodes. See *Known
  limitations*.
- **Retrieval evaluation harness** (`eval/`) — scores the live retrieval path
  (`SearchEngine` → `ContextRehydrator`) against a committed labelled dataset,
  reporting Recall@{1,5,10}, MRR and nDCG@10. Current result: **Recall@10 =
  0.958** against a target of ≥ 0.85 — a retrieval-quality number, in which
  ranking is effectively semantic (not fusion evidence). The report now carries a
  **config snapshot + fingerprint**, so a quoted number travels with the fusion
  weights and retrieval settings that produced it. Regenerate with
  `python eval/run_eval.py --rebuild`; exits non-zero below target, so it can gate
  CI.
- **Performance benchmark harness** (`scripts/bench/make_corpus.py`,
  `scripts/bench/benchmark.py`) → `bench/results/REPORT.md`. Deterministic corpus
  (fixed seed), real pipeline, real MiniLM, live `SearchEngine().search()`.
  Measured **627 docs/min** (target ≥ 500) and **retrieval p50 40 ms** (target
  < 300) at 99,702 chunks on an Apple M5 MacBook. Emits a throughput-vs-index-size
  curve. One command: `bash scripts/demo/phase1_demo.sh`.
- **Recordable phase demos** — `scripts/demo/phase1_demo.sh` (throughput +
  latency) and `scripts/demo/phase3_demo.sh` (ingest → `upii ask --debug` →
  eval → Recall@10, with a control run that shows the non-semantic signals do not
  affect ranking today).
- **PyPI packaging** — `pyproject.toml` metadata, `[dev]` and `[overlay]` extras,
  and `.github/workflows/pypi-publish.yml` publishing on `v*` tags via Trusted
  Publishing (OIDC, no stored token).
- **CI** (`.github/workflows/ci.yml`) — pytest on Python 3.10/3.11/3.12 across
  ubuntu/macos/windows, plus a wheel build that smoke-tests `upii --help`.
- `tests/test_version.py` — fails if `pyproject.toml` and `upii.__version__`
  drift apart.
- `tests/test_batch_ingest.py` — batch ingest matches the per-document path
  exactly, and a mid-batch edit cannot resurrect deleted vectors.
- An index of headline numbers and their artifacts under `docs/` (since removed from
  the repository).
- `docs/mcp_server_scope.md` — scope for exposing `upii_search` / `upii_ask` as
  local MCP tools.
- This changelog.

### Changed
- README rewritten for a public developer audience: cited-answer example,
  quickstart and comparison table, replacing the previous internal
  framing.
- Repository prepared for public release — internal strategy, product-requirement
  and programme material is no longer tracked (retained locally via
  `.gitignore`); remaining docs, source comments and benchmark scripts reworded
  to neutral technical language.
- `requires-python` narrowed to `>=3.10,<3.13`, matching the tested matrix.
- Eval baseline regenerated. Rewording an eval **fixture**
  (`eval/dataset/corpus/performance_slo.md`) changed its chunk hashes and the
  corpus fingerprint, moving one query's first hit from rank 2 to 3: MRR
  0.917 → 0.903 and nDCG@10 0.918 → 0.911. Recall@10 — the target metric — is
  unchanged at 0.958. Two consecutive runs are byte-identical, so the harness
  itself is deterministic; `eval/results/` now matches what
  `python eval/run_eval.py --rebuild` produces.
- `release.yml` builds on Python 3.11; it previously built on 3.9, which
  `requires-python` now excludes.
- README documents the knowledge-graph gap in an explicit **Known gaps** block;
  the previous text listed KG visualization and tri-signal fusion as working.
- Project URLs in `pyproject.toml` (and this changelog's compare links) point at
  the actual repository, `github.com/maddymaster/UPII`.

### Fixed
- **Ingestion throughput — 145 → 627 docs/min (4.3×).** `LocalVectorStore.add()`
  ran **once per document** (`open_table` + `table.add`), so every document
  appended a new LanceDB version and per-append cost grew with the index —
  throughput decayed from 486 to 88 docs/min as the corpus grew. New
  `ingest_documents()` in `src/upii/ingestion/pipeline.py` batches vector writes
  (one append per N documents) and skips the delete-before-add on non-forced
  ingests; `upii ingest` is wired to it. This was algorithmic, not hardware: it is
  what moved the Phase 1 ingestion metric from MISS to PASS. Phase 2's dedup / edit
  / delete semantics and 100% hash reproducibility are unchanged (both paths share
  one core; `scripts/bench/scale_check.py` still passes all 12 invariants).
- `upii ask --debug` fusion table no longer truncates its signal columns to
  ellipses on a normal-width terminal; the free-text chunk column yields width
  instead.
- `psutil` is declared as a dev dependency. `tests/perf/test_long_running.py`
  imported it without declaring it, so `pytest` failed at collection on a fresh
  clone.
- `tests/test_rag.py` asserted a contract `LocalLLM` no longer implements
  (raising `ModelError` on backend failure, and an "I don't know" answer with no
  context). Updated to the current mock-fallback contract — the system always
  responds — and pinned to the local path, so a developer with `GEMINI_API_KEY`
  exported no longer sends test prompts to the real API.

### Known limitations
- **The knowledge graph is not populated by ingestion.** Entity extraction runs on
  your *query*, but no ingest path writes entities or edges, so:
  - the **relational fusion signal contributes 0** on every query — retrieval is
    effectively semantic in this release;
  - **`upii knowledge --graph` renders empty** on a real corpus (only `upii demo`
    seeds nodes).

  The temporal signal is likewise a uniform recency offset on a bulk-ingested
  corpus, so it cannot reorder results. `bash scripts/demo/phase3_demo.sh`
  demonstrates exactly this (STEP 3b: zeroing the temporal and relational weights
  leaves the ranking unchanged). Wiring entity extraction into the ingestion
  pipeline is targeted for the next release (T1.4); it also requires replacing the
  regex entity extractor, which cannot recover most entity names from a query.

## [0.5.0] - 2026-06-30

Deterministic, reproducible, content-addressed ingestion.

**Headline:** an independent re-ingest reproduces **100% of chunk hashes**.

### Added
- **Content-addressed identity** — documents and chunks are identified by a hash
  of their content. No random UUIDs, no wall-clock, no path dependence: the same
  input yields the same memory state.
- **A single deterministic ingestion pipeline** (`src/upii/ingestion/pipeline.py`)
  shared by `ingest`, the `watch`-approve flow and the demo seed, so dedup / edit
  / delete semantics are defined once and cannot drift:
  - *dedup* — re-ingesting unchanged bytes is a no-op;
  - *edit* — a changed file re-chunks only what changed, untouched chunk hashes
    stay stable, and the prior version's chunks, vectors and metadata are purged;
  - *delete* — `remove_document` cleans chunks, vectors and metadata together.
- **Reproducibility harness** — `scripts/bench/scale_check.py` writes
  `bench/results/scale_REPORT.md`; validated locally to ~3,000 chunks.
- **Recordable demo** — `scripts/demo/repro_demo.sh` ingests, then re-ingests to
  an identical state.
- Determinism tests: `tests/test_chunk_determinism.py` (same corpus twice, and in
  shuffled order, yields identical hashes) and `tests/test_incremental.py`
  (dedup / edit / delete count assertions against SQLite and the vector store).

### Fixed
- Deterministic audit-log ordering in the ambient watcher.
- Cross-platform build scripts and release CI (`upload/download-artifact@v4`).

### Docs
- `docs/phase2_reproducibility_audit.md` — non-determinism audit of the chunker
  and ingest path: seven findings, each with its resolution.

[Unreleased]: https://github.com/maddymaster/UPII/compare/v0.11.0...HEAD
[0.11.0]: https://github.com/maddymaster/UPII/compare/v0.10.1...v0.11.0
[0.10.1]: https://github.com/maddymaster/UPII/compare/v0.10.0...v0.10.1
[0.10.0]: https://github.com/maddymaster/UPII/compare/v0.9.1...v0.10.0
[0.9.1]: https://github.com/maddymaster/UPII/compare/v0.9.0...v0.9.1
[0.9.0]: https://github.com/maddymaster/UPII/compare/v0.8.1...v0.9.0
[0.8.1]: https://github.com/maddymaster/UPII/compare/v0.8.0...v0.8.1
[0.8.0]: https://github.com/maddymaster/UPII/compare/v0.7.1...v0.8.0
[0.7.1]: https://github.com/maddymaster/UPII/compare/v0.7.0...v0.7.1
[0.7.0]: https://github.com/maddymaster/UPII/compare/v0.6.0...v0.7.0
[0.6.0]: https://github.com/maddymaster/UPII/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/maddymaster/UPII/releases/tag/v0.5.0
