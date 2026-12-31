# UPII additional commercialisation roadmap

This page adds a separate set of planned work to the open-source UPII engine. It is an
addition to UPII's existing roadmap and milestones, which keep their scope, order and dates.
The existing roadmap and milestones always take priority. No existing milestone depends on
the items below.

The target for building these additional items is **31 January 2027**. This target applies
only to the additional work on this page. Items move only when the change is merged and
released. For what works today, see the [README](../README.md#status).

Priorities (within this additional work only):

- **P0**: needed before UPII can serve several organisations or users from one deployment,
  or read common office documents.
- **P1**: improves quality, cost visibility or deployment for teams.
- **P2**: differentiators that build on the items above.

## Today (0.10.1)

- Cited answers over PDF, plain text, Markdown and exported mail (`.mbox`).
- Incremental ingest at file level: unchanged files are skipped; a changed file is
  re-indexed in full.
- Local-first: embeddings, vector store, metadata and the local answer model stay on the
  device unless a remote answer model is chosen.
- One shared API key for the local HTTP API. One memory store per folder, with no
  tenant, user or permission separation.
- Token and latency counts per answer.

## Commercialisation track (additional)

Work that lets teams embed UPII in products that serve many organisations or users.

| # | Item | Priority | Status in 0.10.1 | Acceptance criteria |
| --- | --- | --- | --- | --- |
| C.1 | Multi-tenant and per-user memory isolation | P0 | Missing. No tenant or user id on stored rows. | Every document, chunk, vector, entity and audit row belongs to a tenant (and optionally a user or workspace). Search, answers, listings, graph and audit never return another tenant's content, including identical text shared by two tenants. Existing stores migrate to a default tenant. |
| C.2 | Permission-based access control | P0 | Missing. One shared API key opens the whole store. | Documents carry access labels; callers are identified as principals. Retrieval filters by permission before ranking and before the prompt is built, so restricted text never reaches the model, answers, citations or listings. |
| C.3 | DOCX, XLSX and PPTX ingestion | P0 (PPTX: P1) | Missing. Only `.pdf`, `.txt`, `.md` and `.mbox` are read; other files are skipped silently. | Word documents (paragraphs, headings, tables), Excel workbooks (per sheet, with sheet names and headers) and PowerPoint decks (slide text and notes) are ingested deterministically. Citations name the file and the sheet or slide. Unreadable files give a clear per-file error. |
| C.4 | Re-index only the changed parts of a modified file | P0 | Partial. Unchanged files are skipped, but a changed file is deleted and fully re-embedded. Chunk ids are content-addressed, but the fixed-size sliding-window chunker shifts later boundaries after an insertion. | After a local edit, only new or changed chunks are embedded; unchanged chunks keep their ids, vectors and citations. Chunking is stable under local edits. The ingest result reports reused and re-embedded chunk counts. |
| C.5 | Learning from human-approved corrections, with quality metrics | P1 | Missing. The approval inbox covers ambient captures only. | A person can record a correction to an answer or its sources. Nothing changes until a person approves it; approved corrections can be listed and reverted. A repeatable evaluation reports answer and citation accuracy before and after. |
| C.6 | Token-savings measurement against a full-context baseline | P1 | Partial. Each answer reports its tokens, and `bench/token_savings.py` compares UPII with whole-corpus and document-level baselines on the sample corpus. | One command reports baseline tokens, UPII tokens and percentage saved, per question and in total, for a question set or usage period, using a local token counter by default. |
| C.7 | On-premises deployment with no data leaving the site | P1 | Partial. Local-first and offline with a local model, but no documented server deployment for an organisation's own premises, no outbound-traffic check and no retention policy. | A deployment guide and container or service definition that run offline after model download; a check that ingest and ask make no outbound connections with a local model; optional retention and a purge command that removes stored text, chunks and vectors. |
| C.8 | Calibrated confidence score on answers | P2 | Weak. UPII abstains below a similarity threshold but returns no confidence for an answer. | Each answer returns a confidence from 0 to 1 based on retrieval score, citation coverage and groundedness, calibrated on a labelled set and reported with a reliability table or calibration error. |
| C.9 | Cross-source entity matching | P2 | Missing. Entities are keyed by exact name and category, so aliases and spelling variants stay separate. | Mentions of the same person, organisation or project are linked across documents and sources, with evidence kept and uncertain matches sent for review. Precision and recall are reported on the committed entity evaluation set. |

## Order

This order applies only to the additional commercialisation items on this page.

1. 8–16 January 2027: P0 first. C.1 isolation, C.3 office documents and C.4 changed-part
   re-indexing start in parallel.
2. 17–21 January 2027: C.2 permissions, after C.1 isolation.
3. 21–25 January 2027: P1. C.7 on-premises deployment, C.5 corrections and C.6
   token-savings reporting.
4. 26–27 January 2027, and any remaining time before 31 January: P2 last. C.8 confidence
   and C.9 entity matching are optional within this target.
5. 28–31 January 2027: readiness check for C.1 to C.4.

Readiness check for shared deployments: two tenants with separate users and permissions,
loaded with PDF, DOCX and XLSX files; every answer cites a source the caller may read;
no answer or citation crosses tenants or permissions; editing one part of a file re-embeds
only the changed chunks. This check applies only to the additional items on this page.

## Other planned areas

Packaging and installers, multi-device sync without a cloud, and permission-aware mail and
calendar connectors are tracked separately. C.1 and C.7 support pilots with several
organisations, and C.7 builds on the packaging work.
