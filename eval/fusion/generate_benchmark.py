#!/usr/bin/env python3
"""Deterministic multi-signal fusion benchmark generator (D-1).

Produces a realistic 200-document workplace corpus (corpus/doc_XXX.md) with
YAML frontmatter dates and 120 labelled queries (queries.json) with a fixed
stratified 40-dev / 80-test split from --seed.

Four balanced query categories (30 each: 10 dev / 20 held-out test):
1. multi_entity: realistic multi-topic notes where people/orgs/projects overlap
   heavily; queries ask about a specific entity-pair decision without copying
   the document header.
2. single_entity: queries naming one specific entity + workplace topic amid
   many same-topic documents.
3. time_sensitive: superseded-state pairs (an older document dated 90-180 days
   ago and a current document dated 1-10 days ago on the same topic/project);
   queries ask for the latest/current status or decision.
4. general_or_broad: regression guardrails — 15 pure semantic queries (no named
   entities) and 15 broad-entity queries mentioning the ubiquitous workspace
   name UPII (half where the gold doc does not literally contain UPII).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
CORPUS_DIR = HERE / "corpus"
QUERIES_PATH = HERE / "queries.json"

PEOPLE = [
    "Dr. Sivan", "Prof. Lin", "Ms. Osei", "Mr. Tanaka",
    "Dr. Ramachandran", "Prof. Alvarez", "Alice Smith", "John Carter",
    "Maria Gonzalez", "David Okafor", "Nina Patel", "Erik Lindqvist",
    "Grace Mensah", "Priya", "Sarah", "Raj",
]

ORGS = [
    "Meridian Systems", "Acme Corp", "Cascade Technologies", "Borealis Institute",
    "Vanguard Labs", "Helios Ventures", "Orion Partners", "Vertex Holdings",
    "Northstar Industries", "Solstice Group", "NASA", "ICEYE",
]

PROJECTS = [
    "Project Omega", "Project Atlas", "Project Borealis", "Project Nimbus",
    "Project Halcyon", "Project Solis", "Operation Kestrel", "Operation Meridian",
    "Codename Vertex", "Codename Zephyr", "Project Larch", "Project Ember",
]

THEMES = [
    {
        "key": "budget",
        "facts": [
            "capped quarterly travel spend at $18,500 after finance flagged overruns",
            "approved a $42,000 dedicated GPU reserve for offline indexing",
            "froze external contractor renewals until Q3 margin targets recover",
            "moved cold archive buckets to glacier storage to save $6,400 monthly",
            "consolidated duplicate analytics seats saving $11,200 annually",
            "deferred workstation upgrades by two quarters to protect runway",
            "negotiated a flat $9,500 quarterly support retainer with zero overage",
            "trimmed the regional offsite venue budget from $35,000 to $21,000",
            "set aside a $15,000 compliance audit contingency line item",
            "eliminated cross-region replication fees worth $4,800 per month",
            "raised the annual engineering training stipend to $2,400 per seat",
            "reallocated $19,000 from marketing toward evaluation hardware",
            "agreed to waive onboarding fees for the first three pilot sites",
            "allocated $7,200 for encrypted off-site tape rotation",
            "earmarked $28,000 for patent filing and IP clearance review",
            "purchased twelve low-RAM test laptops totaling $8,900",
            "declined the $55,000 third-party dataset quote in favor of internal logs",
            "extended the co-working annex lease at a 12% lower per-desk rate",
        ],
        "q_multi": "What cost or spend action did {p1} agree on with {org}?",
        "q_single": "What spend adjustment was recorded in the {proj} budget review?",
        "body": (
            "# Quarterly Budget & Spend Review — {code}\n\n"
            "Attendees: {p1}, {p2}, and finance counterparts from {org}.\n"
            "Scope: quarterly cost review covering {proj}.{upii_line}\n\n"
            "During the review, {p1} walked through actuals against the quarterly forecast "
            "and variance drivers across infrastructure, licensing, and staffing. After "
            "comparing three cost scenarios with {org}, the team {fact}. "
            "{p2} will track the updated ledger line in next month's close and flag any "
            "variance exceeding five percent on {proj}."
        ),
    },
    {
        "key": "incident",
        "facts": [
            "exhausted the SQLite write-ahead pool during a burst of concurrent re-ingests",
            "left an orphaned maintenance lock file after an abrupt power loss",
            "produced mismatched chunk hashes when CRLF line endings normalized mid-batch",
            "triggered an out-of-memory kill when a 400MB PDF bypassed the size guard",
            "rejected valid sync tokens because the edge host drifted by nine minutes",
            "leaked file descriptors in the directory watcher after 10,000 rapid saves",
            "caused a retry storm when exponential backoff reset on HTTP 429 responses",
            "grew LanceDB fragment count past 8,000 after compaction silently skipped",
            "aborted batch ingestion on a legacy Latin-1 spreadsheet export",
            "deadlocked two background workers acquiring entity and chunk tables in reverse order",
            "reloaded the embedding model four times in parallel on cold start",
            "filled the /tmp partition with uncompressed OCR scratch images",
            "dropped local webhook deliveries after an internal self-signed cert expired",
            "stalled the staging inbox when a malformed JSON header raised an uncaught KeyError",
            "entered an infinite traversal loop on a recursive folder symlink",
            "inserted zero-norm vectors for blank scanned pages causing NaN distances",
            "let the SQLite WAL file grow to 4GB because a read cursor stayed open overnight",
            "hung the entity parser for 18 seconds on a 50KB minified log line",
        ],
        "q_multi": "What outage root cause did {p1} trace with {org}?",
        "q_single": "What caused the production outage documented for {proj}?",
        "body": (
            "# Production Incident Postmortem — {code}\n\n"
            "Incident commander: {p1}; partner engineering contact: {p2} ({org}).\n"
            "Affected system: {proj}.{upii_line}\n\n"
            "Alerting fired at 03:14 UTC after elevated p99 latency and failed health checks. "
            "Investigation by {p1} and {org} traced the root cause: the service {fact}. "
            "Mitigation restored normal throughput within 42 minutes. {p2} added a regression "
            "test and automated pre-flight check to prevent recurrence on {proj}."
        ),
    },
    {
        "key": "vendor",
        "facts": [
            "required source-code escrow and a 90-day transition assistance clause",
            "mandated strict on-premise data residency with zero telemetry egress",
            "locked in a three-year volume discount capped at 4% annual uplift",
            "made annual third-party penetration test reports a renewal condition",
            "negotiated a 30-day termination-for-convenience window without penalty",
            "secured 25% monthly service credits if uptime drops below 99.9%",
            "bundled SAML single sign-on at no extra per-seat surcharge",
            "added full intellectual-property indemnification up to 2x contract value",
            "included fifty free staging seats for continuous integration testing",
            "required 60 days written notice before adding any new subprocessor",
            "retained annual customer audit rights over encryption key handling",
            "froze professional-services hourly rates through December 2028",
            "mandated twelve months notice before deprecating any v2 endpoint",
            "raised the data-breach liability cap to three times annual fees",
            "switched from upfront annual prepayment to quarterly arrears billing",
            "assigned a named technical account manager with 4-hour response SLA",
            "guaranteed lossless Parquet and JSONL data export upon offboarding",
            "credited 100% of the paid pilot fee toward the first-year subscription",
        ],
        "q_multi": "What commercial clause did {p1} finalize with {org}?",
        "q_single": "What vendor contract clause was agreed with {org}?",
        "body": (
            "# Vendor Selection & Contract Memo — {code}\n\n"
            "Procurement lead: {p1}; legal reviewer: {p2}; counterparty: {org}.\n"
            "Program: {proj}.{upii_line}\n\n"
            "Following the RFP scorecard and reference calls, {p1} recommended proceeding with "
            "{org} subject to redline sign-off. In the final commercial terms for {proj}, the "
            "agreement {fact}. {p2} confirmed the MSA exhibits align with internal procurement "
            "policy and queued execution for Friday."
        ),
    },
    {
        "key": "architecture",
        "facts": [
            "tuned IVF-PQ partitions to 64 centroids cutting p95 query latency to 38ms",
            "standardized recursive chunking at 800 characters with 150-character overlap",
            "switched embedding inference to 64-text micro-batches yielding 3.4x throughput",
            "enabled WAL mode with 64MB mmap_size reducing metadata lookup p99 to 4ms",
            "benchmarked int8 scalar quantization with under 0.4% Recall@10 loss",
            "content-addressed chunks by SHA-256 of normalized text and chunker config",
            "widened candidate pool from 20 to 50 before multi-signal re-ranking",
            "deferred loading the cross-encoder until first search cutting startup by 1.2s",
            "added a composite SQLite index on (entity_id, chunk_hash) speeding joins 9x",
            "replaced polling with Unix-domain socket streaming for live overlay updates",
            "bounded worker RSS to 1.5GB using explicit tensor buffer reuse",
            "tracked file mtime and inode before hashing to skip unchanged directories",
            "pre-warmed HNSW graph pages on daemon boot to eliminate first-query spikes",
            "replaced the pure-Python PDF reader with poppler pdftotext for 6x faster parsing",
            "introduced forward-only numbered SQLite migrations in schema_migrations",
            "scheduled weekly fragment compaction whenever deleted rows exceed 15%",
            "capped context assembly at 3,200 tokens with strict per-document diversity",
            "debounced filesystem events by 750ms to coalesce editor autosaves",
        ],
        "q_multi": "What systems optimization did {p1} and {org} sign off on?",
        "q_single": "What latency or design optimization was approved by {p1}?",
        "body": (
            "# Architecture & Latency Review — {code}\n\n"
            "Design owner: {p1}; review panel: {p2} and systems architects from {org}.\n"
            "Target subsystem: {proj}.{upii_line}\n\n"
            "Benchmarks on the 50,000-chunk stress fixture showed tail latency creeping past "
            "SLO under concurrent load. After profiling with {org}, {p1} {fact}. "
            "{p2} verified that p95 latency and memory footprint stayed within budget across "
            "all {proj} regression scenarios."
        ),
    },
    {
        "key": "security",
        "facts": [
            "enforced AES-256-GCM encryption for local SQLite backups at rest",
            "blocked ingestion of files matching AWS or private-key regex signatures",
            "restricted local API binding strictly to 127.0.0.1 with a per-boot bearer token",
            "added optional pre-index redaction for Aadhaar, PAN, and SSN patterns",
            "published CycloneDX SBOMs signed with Sigstore cosign on every release",
            "pinned all transitive Python wheel hashes in requirements.lock",
            "logged every MCP tool invocation with timestamp, caller, and chunk count",
            "stripped raw document snippets from crash reports and debug logs",
            "hardened the local web viewer with a strict Content-Security-Policy header",
            "zeroed and unlinked temporary OCR files immediately after chunking",
            "split read-only search tokens from write-enabled ingest tokens in the API",
            "canonicalized all file loader paths to reject symlink escapes outside root",
            "disabled fallback to unverified SSL contexts in optional email connectors",
            "automated 90-day rotation for local HMAC signing keys without re-indexing",
            "verified zero outbound DNS or TCP packets during a 24-hour air-gapped soak",
            "capped archive expansion ratio at 20:1 to prevent zip-bomb DoS during ingest",
            "audited every SQLite query to confirm 100% parameterized bindings",
            "wrapped retrieved passages in explicit untrusted-context delimiters",
        ],
        "q_multi": "What security safeguard did {p1} establish with {org}?",
        "q_single": "What compliance control was recorded in the {proj} security audit?",
        "body": (
            "# Security & Compliance Audit — {code}\n\n"
            "Lead auditor: {p1}; engineering liaison: {p2}; external assessor: {org}.\n"
            "Audited scope: {proj}.{upii_line}\n\n"
            "The quarterly threat-model and compliance review assessed local storage, IPC "
            "boundaries, and ingestion hygiene. To close the high-priority finding raised by "
            "{org}, {p1} {fact}. {p2} attached verification evidence to the {proj} compliance "
            "dossier ahead of enterprise sign-off."
        ),
    },
    {
        "key": "pilot",
        "facts": [
            "deployed the standalone installer onto 35 air-gapped field engineering laptops",
            "validated bilingual Kannada-English circular ingestion across 1,200 scanned pages",
            "achieved 96.4% verified source attribution during the legal acceptance test",
            "passed the 200ms p95 search gate on 8GB RAM Windows workstations",
            "enabled the local MCP server inside the analyst desktop client without admin rights",
            "turned on background folder watching for the shared quarterly reports drive",
            "demonstrated 100% abstention on 25 out-of-scope policy questions during UAT",
            "delivered a signed PyInstaller executable removing the Python runtime prerequisite",
            "walked department heads through the interactive HTML entity graph export",
            "imported 4,800 legacy Confluence markdown exports with zero duplicate chunks",
            "embedded a local thumbs-up/down log to track weekly citation precision",
            "resolved Windows Defender false positives by code-signing the release binary",
            "benchmarked Apple Silicon MPS embeddings at 410 chunks per second",
            "ran two 45-minute hands-on workshops for 28 operations analysts",
            "integrated nightly SQLite snapshot copies into the site IT backup script",
            "added a doctor warning whenever local index size exceeds 75% of free disk",
            "added saved query presets for weekly compliance and procurement briefings",
            "fixed nested table cell extraction in Word tender documents before go-live",
        ],
        "q_multi": "What deployment milestone did {p1} complete with {org}?",
        "q_single": "What rollout milestone was completed for {proj}?",
        "body": (
            "# Pilot Rollout & Milestone Check-in — {code}\n\n"
            "Deployment lead: {p1}; customer champion: {p2} at {org}.\n"
            "Rollout track: {proj}.{upii_line}\n\n"
            "Week-four check-in covered adoption telemetry, user feedback, and acceptance "
            "criteria. Together with {org}, {p1} {fact}. {p2} confirmed all phase-one "
            "deliverables for {proj} are green and scheduled the phase-two scoping call."
        ),
    },
]

# 30 superseded-state pairs (60 docs): older (90-180 days ago) vs recent (1-10 days ago)
# Same project/topic, updated decision/owner/target so temporal recency resolves the tie!
TIME_SENSITIVE_SPECS = [
    ("Project Omega", "embedding model", "selected bge-small-en-v1.5 for initial prototyping", "switched to all-MiniLM-L6-v2 for lower RAM footprint on 8GB laptops"),
    ("Project Atlas", "release date", "targeted October 15 for the v0.8 beta cut", "moved the v0.9 general release target to January 18"),
    ("Project Borealis", "storage backend", "evaluated ChromaDB for local vector persistence", "standardized on embedded LanceDB with weekly fragment compaction"),
    ("Project Nimbus", "primary owner", "assigned interim engineering ownership to John Carter", "handed full engineering ownership to Dr. Sivan"),
    ("Project Halcyon", "p95 latency SLO", "set the initial search p95 latency target at 450ms", "tightened the search p95 latency SLO to 180ms"),
    ("Project Solis", "pilot customer count", "scoped the phase-one pilot to two internal teams", "expanded the active pilot to five enterprise divisions"),
    ("Operation Kestrel", "chunk size setting", "configured the recursive chunker at 1,500 characters", "reduced the default chunk size to 800 characters with 150 overlap"),
    ("Operation Meridian", "backup cadence", "ran manual weekly SQLite dumps to an external drive", "automated nightly AES-256 encrypted backup snapshots"),
    ("Codename Vertex", "licensing tier", "proposed an Apache-2.0 core with paid desktop plugin", "adopted dual MIT core plus enterprise support subscription"),
    ("Codename Zephyr", "default local LLM", "tested llama3.1:8b as the default offline answerer", "standardized on qwen2.5:7b-instruct for stronger citation faithfulness"),
    ("Project Larch", "hardware target", "required 32GB unified memory for desktop deployment", "validated smooth operation on 8GB RAM Windows and macOS laptops"),
    ("Project Ember", "support response SLA", "offered best-effort 48-hour email support during alpha", "upgraded enterprise pilot accounts to a 4-hour Sev-1 SLA"),
    ("Project Omega", "abstention threshold", "used a loose 0.12 cosine similarity pre-filter", "raised the cosine abstention pre-filter to 0.22 after UAT"),
    ("Project Atlas", "installer format", "distributed a manual pip virtualenv install script", "shipped signed single-file PyInstaller bundles for macOS and Windows"),
    ("Project Borealis", "graph visualization", "exported raw Graphviz DOT files for manual rendering", "built an interactive self-contained HTML knowledge graph viewer"),
    ("Project Nimbus", "quarterly cloud spend", "budgeted $3,200 per month for staging CI runners", "cut CI runner spend to $950 per month using local DGX workers"),
    ("Project Halcyon", "PDF ingestion engine", "used pypdf pure-Python extraction for tender files", "migrated PDF extraction to poppler pdftotext for 6x speedup"),
    ("Project Solis", "MCP transport mode", "exposed the MCP bridge over unauthenticated localhost HTTP", "switched the MCP server to stdio with strict workspace scoping"),
    ("Operation Kestrel", "onboarding buddy", "paired new ML hires with Sarah for week-one setup", "assigned Priya as the permanent retrieval-eval onboarding buddy"),
    ("Operation Meridian", "offsite venue", "shortlisted Coorg resorts for the Q2 team offsite", "booked the Mysuru conference center to keep travel under budget"),
    ("Codename Vertex", "OCR language pack", "supported English-only scanned PDFs in v0.5", "enabled bilingual Kannada and English OCR for government circulars"),
    ("Codename Zephyr", "telemetry policy", "collected opt-in anonymized crash counts during alpha", "disabled all outbound telemetry by default for air-gapped compliance"),
    ("Project Larch", "vector quantization", "stored uncompressed float32 embeddings in LanceDB", "enabled int8 scalar quantization cutting index disk size by 68%"),
    ("Project Ember", "key rotation period", "rotated local API signing keys annually", "automated 90-day HMAC key rotation without requiring re-indexing"),
    ("Project Omega", "benchmark suite", "tracked retrieval quality on 12 hand-crafted notes", "expanded retrieval evaluation to a 120-query dev/test benchmark"),
    ("Project Atlas", "watcher debounce", "re-indexed files immediately on every save event", "added a 750ms debounce window to coalesce rapid editor autosaves"),
    ("Project Borealis", "CSV parser policy", "assumed comma-separated UTF-8 CSV exports only", "added automatic dialect sniffing for semicolon European CSV files"),
    ("Project Nimbus", "audit log retention", "kept MCP tool call logs in memory for one session", "persisted structured MCP audit logs in SQLite for 180 days"),
    ("Project Halcyon", "daemon memory cap", "allowed background indexing to use up to 2GB RAM", "capped idle daemon RSS at 150MB with two-core nice throttling"),
    ("Project Solis", "pricing model", "quoted flat $50,000 annual site licenses in early talks", "moved to tiered per-seat pricing starting at $24 per user monthly"),
]

# 30 standalone general / broad-entity docs (15 pure semantic + 15 broad UPII)
GENERAL_GUARDRAILS = [
    ("How long are cold-storage encrypted backups retained before rotation?",
     "Cold-storage encrypted backups follow a 180-day retention window before cryptographic rotation.", False),
    ("What is the standard debounce interval for desktop autosave bursts?",
     "Desktop autosave bursts are coalesced using a 750-millisecond debounce window.", False),
    ("Which serialization format is used for lossless archive exports?",
     "Lossless archive exports are serialized as Zstandard-compressed JSONL bundles.", False),
    ("How many CPU cores are reserved for background indexing in quiet mode?",
     "Quiet-mode background indexing caps worker concurrency at two physical CPU cores.", False),
    ("What is the maximum archive expansion ratio allowed during ingestion?",
     "Archive ingestion enforces a strict 20-to-1 expansion ceiling to block zip bombs.", False),
    ("Which day and time window is reserved for scheduled maintenance?",
     "Scheduled maintenance windows are restricted to Sunday 02:00-04:00 UTC.", False),
    ("What is the target cold-start budget for the local CLI?",
     "The local CLI targets a cold-start budget under 400 milliseconds before first output.", False),
    ("How often are local HMAC signing keys rotated?",
     "Local HMAC signing keys rotate automatically every 90 calendar days.", False),
    ("What is the minimum free-disk warning threshold in the health check?",
     "The health check raises a disk warning once the index exceeds 75% of free space.", False),
    ("Which checksum algorithm is used for content-addressed chunk IDs?",
     "Content-addressed chunk identifiers are derived from SHA-256 digests of normalized text.", False),
    ("What is the default context token ceiling before answer synthesis?",
     "Context assembly caps retrieved passages at 3,200 tokens with per-source diversity.", False),
    ("How are retrieved passages isolated against prompt injection?",
     "Retrieved passages are enclosed in explicit untrusted-context XML delimiters.", False),
    ("What is the written scorecard deadline after a candidate interview?",
     "Interviewers must submit written scorecards within 24 hours of each session.", False),
    ("Which file lists glob patterns excluded from folder watching?",
     "Folder watching skips paths matched by glob rules in a local .upiiignore file.", False),
    ("What idle RAM ceiling does the desktop daemon target?",
     "The background desktop daemon targets an idle resident memory footprint under 150MB.", False),
    # 15 broad-entity queries mentioning ubiquitous "UPII" (7 gold says UPII, 8 gold does NOT)
    ("How does UPII verify zero network egress during air-gapped operation?",
     "Air-gapped verification captures packet traces over 24 hours confirming zero outbound DNS or TCP traffic.", True),
    ("How does UPII prevent duplicate chunks when a folder is re-ingested?",
     "Re-ingesting an unchanged folder skips identical SHA-256 content hashes so no duplicate vectors appear.", False),
    ("What local HTTP address does UPII bind its API server to?",
     "The local API server binds exclusively to loopback 127.0.0.1 with a per-boot bearer token.", True),
    ("How does UPII handle interrupted batch folder ingestion?",
     "Interrupted batch folder ingests checkpoint completed files and resume without re-embedding prior chunks.", False),
    ("Which SQLite journaling mode does UPII enable for concurrent reads?",
     "SQLite runs in WAL journaling mode with a 64MB memory-mapped I/O window.", True),
    ("How does UPII avoid false-positive antivirus blocks on Windows?",
     "Windows release binaries are Authenticode code-signed to eliminate Defender false positives.", False),
    ("What SBOM format does UPII publish alongside release artifacts?",
     "Every release publishes a CycloneDX software bill of materials signed with Sigstore cosign.", True),
    ("How does UPII keep crash diagnostic bundles privacy-safe?",
     "Diagnostic bundles scrub raw document snippets and export only structured metadata and stack traces.", False),
    ("What happens in UPII when a question has no supporting evidence?",
     "When no candidate passes the 0.22 cosine gate, the answerer abstains instead of hallucinating.", True),
    ("How does UPII handle semicolon-delimited European CSV spreadsheets?",
     "CSV ingestion sniffs dialect delimiters automatically so semicolon-separated sheets parse cleanly.", False),
    ("How does UPII prevent symlink loops during recursive directory scans?",
     "The directory loader tracks canonical realpaths and halts on recursive symlink cycles.", True),
    ("What tie-breaker does UPII use when two chunks have identical fusion scores?",
     "Equal fusion scores break deterministically by ascending chunk_hash for reproducible rankings.", False),
    ("How does UPII protect local backup files at rest?",
     "Local backup snapshots are encrypted at rest with AES-256-GCM before leaving the workspace.", True),
    ("How does UPII speed up entity-to-chunk joins at query time?",
     "A composite SQLite index on entity_id and chunk_hash accelerates graph lookups ninefold.", False),
    ("How does UPII reduce first-query latency after daemon startup?",
     "Daemon boot pre-warms HNSW index pages so the first interactive search avoids cold-disk stalls.", False),
]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--seed", type=int, default=20261230)
    args = ap.parse_args()
    rng = random.Random(args.seed)

    # Fixed reference date matching Dec 30, 2026 (so recency scores are deterministic)
    ref_date = datetime(2026, 12, 30)

    CORPUS_DIR.mkdir(parents=True, exist_ok=True)
    for old in CORPUS_DIR.glob("doc_*.md"):
        old.unlink()

    doc_idx = 0
    entity_docs = []

    # 1. 108 entity-rich workplace docs (6 themes x 18 docs), all dated ~30-45 days ago
    used_pairs = set()
    for theme in THEMES:
        for fact in theme["facts"]:
            while True:
                p1, p2 = rng.sample(PEOPLE, 2)
                org = rng.choice(ORGS)
                proj = rng.choice(PROJECTS)
                if (theme["key"], p1, org) not in used_pairs:
                    used_pairs.add((theme["key"], p1, org))
                    break
            has_upii = (doc_idx % 3 == 0)
            age_days = rng.randint(25, 45)
            dt = (ref_date - timedelta(days=age_days)).strftime("%Y-%m-%d")
            fname = f"doc_{doc_idx:03d}.md"
            upii_line = " Tracked under the UPII workspace." if has_upii else ""
            content = (
                f"---\ndate: {dt}\n---\n"
                + theme["body"].format(
                    code=f"{theme['key'].upper()}-{doc_idx:03d}",
                    p1=p1, p2=p2, org=org, proj=proj, fact=fact, upii_line=upii_line,
                )
                + "\n"
            )
            (CORPUS_DIR / fname).write_text(content)
            entity_docs.append({
                "filename": fname, "theme": theme["key"], "theme_obj": theme,
                "p1": p1, "org": org, "proj": proj,
            })
            doc_idx += 1

    # 2. 60 time-sensitive docs (30 old + 30 recent pairs)
    time_queries = []
    for i, (proj, topic, old_fact, new_fact) in enumerate(TIME_SENSITIVE_SPECS):
        old_age = rng.randint(100, 180)
        new_age = rng.randint(1, 7)
        old_dt = (ref_date - timedelta(days=old_age)).strftime("%Y-%m-%d")
        new_dt = (ref_date - timedelta(days=new_age)).strftime("%Y-%m-%d")

        old_fname = f"doc_{doc_idx:03d}.md"
        old_text = (
            f"---\ndate: {old_dt}\n---\n"
            f"# {proj} — {topic.title()} Decision\n\n"
            f"In the earlier review of {proj} covering {topic}, the team {old_fact}. "
            f"This record captures the {topic} configuration agreed for {proj} at that time.\n"
        )
        (CORPUS_DIR / old_fname).write_text(old_text)
        doc_idx += 1

        new_fname = f"doc_{doc_idx:03d}.md"
        new_text = (
            f"---\ndate: {new_dt}\n---\n"
            f"# {proj} — {topic.title()} Decision\n\n"
            f"In the updated review of {proj} covering {topic}, the team {new_fact}. "
            f"This record captures the {topic} configuration agreed for {proj} going forward.\n"
        )
        (CORPUS_DIR / new_fname).write_text(new_text)
        doc_idx += 1

        time_queries.append({
            "id": f"q_time_{i:02d}",
            "category": "time_sensitive",
            "subcategory": topic,
            "query": f"What is the latest {topic} decision for {proj}?",
            "gold_sources": [new_fname],
        })

    # 3. 30 standalone general / broad-entity policy docs (dated ~30 days ago)
    general_queries = []
    for i, (q_text, g_sentence, doc_mentions_upii) in enumerate(GENERAL_GUARDRAILS):
        fname = f"doc_{doc_idx:03d}.md"
        dt = (ref_date - timedelta(days=30)).strftime("%Y-%m-%d")
        upii_tag = " This applies across all UPII deployments." if doc_mentions_upii else ""
        text = (
            f"---\ndate: {dt}\n---\n"
            f"# Engineering Policy Note {i + 1:02d}\n\n"
            f"Standard operating guidance: {g_sentence}{upii_tag} "
            f"Teams must verify compliance during release readiness checks.\n"
        )
        (CORPUS_DIR / fname).write_text(text)
        doc_idx += 1
        general_queries.append({
            "id": f"q_gen_{i:02d}",
            "category": "general_or_broad",
            "subcategory": "broad_upii" if "UPII" in q_text else "pure_semantic",
            "query": q_text,
            "gold_sources": [fname],
        })

    # Build 30 multi_entity and 30 single_entity queries from disjoint entity_docs
    rng.shuffle(entity_docs)
    multi_queries = []
    for i, d in enumerate(entity_docs[:30]):
        multi_queries.append({
            "id": f"q_multi_{i:02d}",
            "category": "multi_entity",
            "subcategory": d["theme"],
            "query": d["theme_obj"]["q_multi"].format(p1=d["p1"], org=d["org"], proj=d["proj"]),
            "gold_sources": [d["filename"]],
        })
    single_queries = []
    for i, d in enumerate(entity_docs[30:60]):
        single_queries.append({
            "id": f"q_single_{i:02d}",
            "category": "single_entity",
            "subcategory": d["theme"],
            "query": d["theme_obj"]["q_single"].format(p1=d["p1"], org=d["org"], proj=d["proj"]),
            "gold_sources": [d["filename"]],
        })

    # Fixed stratified 10 dev / 20 test per category -> 40 dev / 80 test total
    def split_stratified(items, n_dev=10):
        arr = list(items)
        rng.shuffle(arr)
        for x in arr[:n_dev]:
            x["split"] = "dev"
        for x in arr[n_dev:]:
            x["split"] = "test"
        return arr

    all_queries = (
        split_stratified(multi_queries, 10)
        + split_stratified(single_queries, 10)
        + split_stratified(time_queries, 10)
        + split_stratified(general_queries, 10)
    )
    all_queries.sort(key=lambda x: (x["split"], x["category"], x["id"]))

    corpus_hash = hashlib.sha256(
        b"".join((CORPUS_DIR / f"doc_{i:03d}.md").read_bytes() for i in range(doc_idx))
    ).hexdigest()[:16]

    payload = {
        "seed": args.seed,
        "corpus_docs": doc_idx,
        "corpus_fingerprint": corpus_hash,
        "counts": {
            "total": len(all_queries),
            "dev": sum(1 for q in all_queries if q["split"] == "dev"),
            "test": sum(1 for q in all_queries if q["split"] == "test"),
        },
        "queries": all_queries,
    }
    QUERIES_PATH.write_text(json.dumps(payload, indent=2) + "\n")
    print(f"Generated {doc_idx} docs and {len(all_queries)} queries "
          f"(dev={payload['counts']['dev']}, test={payload['counts']['test']}, "
          f"fingerprint={corpus_hash})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
