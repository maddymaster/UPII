# ADR 0001: Multi-device sync without a cloud

- Status: Proposed (not approved; no implementation until it is)
- Scope: one person, several of their own devices (desktop or laptop, phone, tablet)
- Decision owner: the project maintainer

## Context

upii is local-first. Embeddings, vectors and metadata stay on the user's own machines, and
no part of the corpus is sent to a server we run. People also want the memory they built on
one device to be searchable on another: a note ingested on a laptop should be findable from a
phone. This ADR compares three ways to do that without adding a cloud service, and recommends
one.

What exists today and matters here:

- **SQLite is the source of truth** (`src/upii/storage/db.py`): `documents`, `chunks`,
  `tasks`, `calendar_events`, `entities`, `entity_edges`, plus local logs and metrics.
- **LanceDB holds the vectors** (`src/upii/storage/vector.py`), one row per chunk, keyed by
  the chunk id.
- **Identity is content-addressed.** A chunk id is the SHA-256 of the chunker settings and the
  chunk text (`src/upii/ingestion/chunker.py`). A document id is a pure function of the
  document's content hash (`src/upii/ingestion/identity.py`). Re-ingesting the same bytes with
  the same settings gives the same ids, so two devices that ingest the same content agree on
  every id without talking to each other.
- **There is one ingest path** (`src/upii/ingestion/pipeline.py`) with defined dedup, edit and
  delete semantics. An edit is a new content hash at the same source path, and the prior version
  at that path is purged. A delete purges chunks, vectors and metadata.
- **Ambient capture is consent-gated.** Captures go to `staging.db` and wait in the approval
  inbox. Only an approved capture becomes durable memory. The staging database also holds the
  audit log.
- Entities are content-addressed too: an entity id is a hash of its name and category, and an
  entity edge written by the ingest path is a hash of the entity id and the chunk id. When the
  same edge is written twice, the higher confidence is kept.
- Some rows still use random ids (UUID v4): extracted `tasks`, calendar events that arrive
  without an id, edges written through the older single-edge helper, and everything in the
  staging database (events, staged documents, audit rows).
- Embeddings come from one model (`all-MiniLM-L6-v2` by default). A query can only be compared
  with vectors made by the same model and settings.
- Paths are machine-specific. `documents.source_path` is an absolute path on the device that
  ingested the file.

## Decision drivers

1. **No cloud.** No relay, no hosted rendezvous, no third-party sync service. Devices talk to
   each other directly on the user's network, or not at all.
2. **Consent is not bypassed.** Nothing captured on any device becomes durable memory without
   the same approval step as today.
3. **Determinism is kept.** Chunk boundaries and ids stay a pure function of content and
   settings. Sync must not make ingest depend on order or time.
4. **No duplicates.** Content-addressed ids are the dedup key across devices.
5. **Deletes are honoured.** "Forget this" on one device must remove it everywhere, including
   from caches, and must not be undone by a stale device coming back online.
6. **Encrypted in transit and at rest** on every device, with explicit pairing. A lost or
   revoked device must not keep receiving data.
7. **Useful offline.** A phone away from home should still answer from what it already holds.
8. **Small enough to build, test and audit.** Every extra moving part is something a security
   reviewer has to understand.

## Options

### Option A: personal hub serving LAN thin clients

One device, usually the desktop or an always-on laptop, is the **hub**. It holds the only copy
of the memory and runs the existing ingest, search and answer paths. Other devices are **thin
clients**. They send queries and captures to the hub over the local network and show the
answers. They store no memory of their own beyond what is on screen.

- **Data-model impact: none to the store.** The hub's SQLite and LanceDB stay as they are.
  New: a device registry on the hub (device id, public key, name, paired-at, revoked-at) and a
  network listener. Today's HTTP API listens on loopback only. A LAN listener has to be a
  separate, authenticated endpoint, so that the loopback API's assumptions do not change.
- **Conflict resolution: not needed.** There is one writer. Captures from a client go into the
  hub's staging inbox like any other capture. They are approved on the hub, or on a client
  through the hub.
- **Pairing and encryption:**
  - **Pairing:** explicit and on the same network. The hub shows a QR code or short code that
    carries its public-key fingerprint and a one-time pairing secret. The client sends its own
    public key, authenticated with that secret, and the hub records it.
  - **In transit:** mutually authenticated encryption with keys pinned at pairing, for example
    TLS 1.3 with pinned self-signed certificates, or a Noise handshake. No certificate
    authority and no internet are needed.
  - **At rest:** only the hub holds data. It relies on full-disk encryption on the hub and, as
    a separate decision, an encrypted SQLite file. Clients hold nothing beyond their keys,
    which go in the platform key store.
- **Offline behaviour: none.** A client with no route to the hub cannot search. Captures made
  offline can only be queued on the client, which is then a local store after all.
- **Effort: smallest.** A LAN listener, pairing, a device registry and a client UI, reusing
  every existing code path. The security surface is one authenticated endpoint.

### Option B: encrypted peer-to-peer replication (CRDT merge)

Every device holds a full replica and can ingest, approve, edit and delete on its own. Devices
exchange changes directly when they meet on the network, and each replica converges to the same
state through a CRDT (conflict-free replicated data type) merge of the SQLite metadata. Vectors
are exchanged as deltas keyed by chunk id, or recomputed locally from the chunk text.

- **Data-model impact: large.**
  - Every replicated table needs a CRDT form. Each row gets a stable global id, a version
    (a hybrid logical clock or a per-device counter), the id of the device that wrote it, and a
    tombstone flag instead of a hard delete.
  - Documents and chunks are almost free: their ids are already content hashes, so an add is a
    set union.
  - Entities and ingest-path edges are close: their ids are content hashes, and the edge rule
    "keep the higher confidence" already merges well.
  - The rest is not. Tasks, id-less calendar events and staging rows use random ids. The same
    task extracted on two devices becomes two rows that must be recognised as one. These ids
    would have to become content-derived, or each table would need its own merge rule.
  - Mutable fields need per-field rules: a task's status, for example.
  - Foreign-key cascades (deleting a document deletes its chunks) are not CRDT operations, so a
    delete has to become a tombstone that each replica applies itself.
  - The edit rule ("same path, new hash, purge the old version") depends on `source_path`. Paths
    differ per device, so the rule needs a device-independent document identity.
  - Vectors are derived data. Each replica can recompute them from chunk text if every device
    runs the same embedding model and chunker settings, or receive them as blobs keyed by chunk
    id, checked against the settings fingerprint.
- **Conflict resolution: needed, and subtle.**
  - Adds of content-addressed rows never conflict.
  - Concurrent edits of the same source path on two devices produce two content hashes. The
    merge has to pick one (last writer wins by logical clock) or keep both as separate
    documents. Either is a user-visible policy.
  - Deletes must win over stale adds. Otherwise a device that was offline brings a forgotten
    document back. This needs tombstones that are kept until every paired device has
    acknowledged them, which never happens for a lost device unless revocation clears it.
  - Approvals of staged captures can race: the same capture could be approved on one device
    and rejected on another.
- **Pairing and encryption:** as in A, but between every pair of devices. Each device holds the
  others' pinned keys. Revoking a device means telling every other device, and each of them
  must refuse it and stop sending to it. Every device holds a full replica, so encryption at
  rest matters on every device, phones and tablets included.
- **Offline behaviour: best.** Every device can do everything offline and catches up when it
  next meets a peer.
- **Effort: largest by a wide margin.**
  - CRDT semantics for a relational schema with cascades, uniqueness constraints and a consent
    workflow.
  - Every replica runs the full ingest and embedding stack, which a phone may not manage for a
    large corpus.
  - Every peer is a write path that a security review has to cover.
  - Convergence has to be tested under partitions, reordering and clock skew.
  - It also puts the determinism rule at risk: if replicas merge task rows or edits
    differently, the same corpus no longer gives the same store.

### Option C: hybrid, a hub of record with offline device caches

One device is the **hub of record**: the only place where ingest, approval, edit and delete
become durable, exactly as today. Other devices hold a **read cache**: a copy of some or all of
the hub's documents, chunks and vectors, which they search locally. They also hold an
**outbox** for captures made on the device. Sync is one-way for memory (hub to device) and
one-way for captures (device outbox to hub staging inbox). Neither direction needs a merge.

- **Data-model impact: small and additive.**
  - **On the hub:**
    - a device registry, as in A;
    - a change log: an append-only sequence of "added chunk/document id" and "removed id"
      entries, written by the existing ingest and delete paths;
    - a settings fingerprint (embedding model, chunker settings) attached to the log.
  - **On a device:**
    - the same SQLite tables and LanceDB layout as today, filled only from the hub;
    - a sync cursor: the last change-log position applied;
    - the outbox.
  - Content-addressed ids make sync a set difference. The device asks for entries after its
    cursor, fetches the chunks and vectors it does not have, and drops the ids marked removed.
  - Rows with random ids (tasks, id-less calendar events) are copied as the hub wrote them.
    They are never created on the device, so no merge rule is needed for them.
  - `source_path` stays the hub's path, shown as provenance. It is not opened on the device.
- **Conflict resolution: designed out.** There is one writer of durable memory.
  - Device captures arrive in the hub's staging inbox as ordinary pending items, so a capture
    made on two devices becomes two pending items that the existing content-hash dedup
    collapses at approval.
  - Deletes are change-log entries that every device applies on its next sync. A device that
    comes back after a long time applies them before it searches again.
  - If the log has been compacted past a device's cursor, the device does a full resync and
    does not guess.
- **Pairing and encryption:**
  - **Pairing:** as in A, with the hub as the only peer each device trusts.
  - **In transit:** as in A.
  - **At rest:** on the hub as in A. On devices, the cache lives in the platform's protected
    app storage, with the platform's file-protection classes, plus an encrypted database file
    if that decision is made for the hub too.
  - **Revocation:** the hub refuses the device and stops serving its cursor. The cache on a lost
    device stays readable only to whoever can unlock that device. This is the residual risk of
    any offline copy, and the user is told so.
  - **Partial sync:** a device can be paired with a subset of the memory (for example, chosen
    sources only) to limit what a lost device exposes.
- **Offline behaviour: good for reading, deferred for writing.**
  - A device searches its cache offline, and answers with citations if it has a local answer
    model, or in retrieval-only mode if not.
  - Captures made offline wait in the outbox and are not durable memory until the hub has them
    and they are approved. This is the same rule as today, so it is not a regression.
  - Search on the device needs the hub's embedding model and settings, so that query vectors
    are comparable with the cached vectors. A device that cannot run that model cannot search
    its cache semantically; see Open questions.
- **Effort: medium.** Everything in A, plus:
  - the change log on the hub;
  - a delta endpoint: ids after a cursor, then chunks and vectors by id;
  - a device-side applier that writes into the existing tables;
  - the outbox.
  There is no merge logic. The ingest pipeline is not duplicated on devices for durable memory;
  devices only run search. Convergence tests are simple: after sync, a device's cache equals the
  hub's state, or the chosen subset of it, id for id.

## Comparison

| | A: hub + thin clients | B: P2P CRDT replication | C: hub of record + device caches |
|---|---|---|---|
| No cloud | Yes | Yes | Yes |
| Store changes | None | Large: clocks and tombstones on every table, content ids for the rest | Small: change log, device registry, cursor |
| Conflicts | None (one writer) | Many, each needs a policy | None for durable memory (one writer) |
| Consent gate | Unchanged | Must be replicated; approvals can race | Unchanged; captures go to the hub inbox |
| Determinism | Unchanged | At risk where merges differ | Unchanged |
| Deletes everywhere | Trivially | Tombstones; risk of resurrection | Change-log entries; full resync if behind |
| Offline read | No | Yes | Yes |
| Offline write | No | Yes | Queued until the hub has it |
| Lost-device exposure | Keys only | Full replica | Cache (full or chosen subset) |
| Security surface | One endpoint | Every peer is a writer | One endpoint plus a read-only feed |
| Effort | Small | Very large | Medium |

## Decision (recommended)

**Option C: a hub of record with offline device caches.**

It is the only option that keeps every current guarantee unchanged: one writer, the consent
gate, deterministic ingest and deletes that reach every device. It also gives phones and
tablets offline search. Option C reuses content addressing for what that is good at: knowing
which chunks and vectors a device already has. It does not ask for the general merge semantics
of option B, which this schema (some random ids, mutable fields, cascades, a consent workflow)
was not designed for.

Option A is a strict subset of C: a device with an empty cache. So the build can start as A
and add the cache and outbox without a redesign. Option B is not ruled out for ever. If
offline writes that become durable without the hub turn out to matter, the change log in C is
the place to start. It would be a separate ADR.

## Consequences

- One device has to be designated the hub and be reachable on the local network for captures
  to become durable and for caches to refresh. Moving the hub role to another device is a
  migration (copy the store, re-pair the devices), not a sync operation.
- The LAN listener is new attack surface. It is separate from the loopback API, it is
  authenticated per device with pinned keys, and it refuses unpaired peers and non-local
  addresses by default.
- Caches on phones and tablets are copies of personal memory. Partial sync, platform file
  protection and revocation limit the exposure but do not remove it, and the documentation has
  to say so plainly.
- Every sync, pairing and revocation is written to the hub's audit log.
- The change log has to be kept until every paired device has consumed it, or compacted with a
  full-resync fallback.
- Device caches must refuse to mix settings. A settings-fingerprint mismatch means a full
  resync, never a partial merge.

## Open questions (to settle before implementation)

1. **Query embedding on devices.** Either the device runs the same embedding model, or it sends
   the query to the hub when reachable and falls back to keyword search over cached chunk text
   when offline. Which phones and tablets can run the model is a measurement for later, not an
   assumption made here.
2. **Encryption at rest on the hub.** Full-disk encryption only, or an encrypted SQLite file
   and vector store as well. This affects backups and the existing tools that open `upii.db`
   directly.
3. **Approving from a device.** Whether a device can approve or reject staged items through the
   hub (a remote call that the hub executes, not a local write), or only view them.
4. **Partial sync granularity:** by source, by folder, by tag, or by time window.
5. **Transport choice:** TLS 1.3 with pinned certificates, or a Noise-based channel. Both meet
   the drivers; the choice depends on the platforms the device client targets.

## Not decided here

The device client's platform and UI, on-device answer models, discovery details on the local
network, and the wire format. Each follows from this decision once it is approved.
