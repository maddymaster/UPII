# Ambient Connectors Demo & Acceptance Checklist (Tranche 2 Milestone 1)

This document records the acceptance criteria and reproducible offline demo for
UPII Tranche 2 Milestone 1: **Ambient connectors — consent-gated mail and/or
calendar capture through an approval inbox**.

## Acceptance Checklist

| # | Criterion | Verification | Status |
|---|-----------|--------------|--------|
| 1 | Mail (`.mbox`, `.eml`) and calendar (`.ics`) connectors exist as registered ambient sources (`email`, `calendar`) | `upii sources list`, `tests/test_ambient_connectors.py` | PASS |
| 2 | Consent is OFF by default; capturing while disabled stages nothing and creates no DB files | `test_consent_off_by_default_captures_nothing`, Demo Step 1 | PASS |
| 3 | Enabling a source persists consent and configured paths in `sources.yaml` and logs an audit entry | `test_cli_sources_consent_and_capture_lifecycle`, Demo Step 2 | PASS |
| 4 | Captured mail is PII-minimised (cards, phones, emails, URLs, IDs redacted in body); captured calendar drops `DESCRIPTION`, `LOCATION`, `ATTACH`, and `VFREEBUSY` | `tests/test_ambient.py`, `test_email_and_calendar_stage_isolated_minimised_and_idempotent` | PASS |
| 5 | Staged captures are isolated in `staging.db` (atomic event + doc transaction) and never retrievable via `upii search` / `upii ask` before approval | `tests/test_ambient_isolation.py`, `tests/test_staging_atomicity.py`, Demo Step 3 | PASS |
| 6 | Re-capturing unchanged `.mbox`/`.eml`/`.ics` files is strictly idempotent across pending, approved, and rejected items | `test_email_and_calendar_stage_isolated_minimised_and_idempotent`, Demo Step 4 | PASS |
| 7 | Approving promotes pinned staged content to durable memory (`upii.db` + LanceDB + `calendar_events` for `.ics`) with distinct per-message/per-event source paths (`file#id`) so multi-item files never overwrite each other | `test_approve_promotes_multi_message_mbox_and_calendar_and_reject_purges`, Demo Step 5 | PASS |
| 8 | Rejecting purges staged content (`parsed_content = NULL`, metadata stripped to `source_type` only, `PRAGMA secure_delete = ON` zeroes freed SQLite bytes) while preserving the audit trail | `tests/test_consent_ux.py`, `test_approve_promotes_multi_message_mbox_and_calendar_and_reject_purges`, Demo Step 6 | PASS |
| 9 | Revoking consent (`upii sources disable <name>`) immediately stops further capture and logs `disable` to `audit_logs` | `test_consent_revocation_stops_capture_and_logs_audit`, Demo Step 7 | PASS |
| 10 | Reproducible offline demo using synthetic data only (zero real personal data, zero paid API calls) | `python scripts/demo_ambient_connectors.py` | PASS |

## Running the Demo

```bash
python scripts/demo_ambient_connectors.py
```

The script runs inside a fresh temporary directory, generates synthetic
`synthetic_mail.mbox` and `synthetic_calendar.ics` fixtures (no real personal
data, no network calls), exercises the full `upii sources` / `upii inbox` /
`upii search` lifecycle, and asserts every isolation and purge invariant.

## Captured Demo Output (Evidence)

```text
========================================================================
UPII Tranche 2 Milestone 1 Demo: Consent-Gated Ambient Connectors
========================================================================

--- Step 1: Consent is OFF by default; capture does nothing ---
$ upii sources list
Ambient Sources                                             
┏━━━━━━━━━━━━┳━━━━━━━━━┳━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┓
┃ Name       ┃ Enabled ┃ Paths ┃ Description                                                           ┃
┡━━━━━━━━━━━━╇━━━━━━━━━╇━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┩
│ filesystem │ No      │ -     │ Monitors approved directories for changes.                            │
│ email      │ No      │ -     │ Consent-gated local mail (.mbox, .eml) capture to the approval inbox. │
│ calendar   │ No      │ -     │ Consent-gated local calendar (.ics) capture to the approval inbox.    │
└────────────┴─────────┴───────┴───────────────────────────────────────────────────────────────────────┘

$ upii sources capture
Source 'email' is disabled (consent off). Nothing captured.
Source 'calendar' is disabled (consent off). Nothing captured.
No capture sources enabled. Run 'upii sources enable <name> --path <path>' first.

--- Step 2: Enable consent for email & calendar and capture to inbox ---
$ upii sources enable email --path /tmp/upii-t2m1-demo-y9_u8jib/fixtures/synthetic_mail.mbox
Enabled email

$ upii sources enable calendar --path /tmp/upii-t2m1-demo-y9_u8jib/fixtures/synthetic_calendar.ics
Enabled calendar

$ upii sources capture
email: staged 2 new item(s) into the approval inbox (not searchable until approved).
calendar: staged 2 new item(s) into the approval inbox (not searchable until approved).

--- Step 3: Verify isolation (staged in inbox, NOT searchable yet) ---
$ upii inbox
Ambient Inbox (Pending)                                                 
┏━━━━━━━━━━┳━━━━━━━━━┳━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━┓
┃ ID       ┃ Type    ┃ Source   ┃ File                   ┃ Preview                               ┃ Time                ┃
┡━━━━━━━━━━╇━━━━━━━━━╇━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━┩
│ e451b9f6 │ created │ email    │ synthetic_mail.mbox    │ From: alex@example.test Date: Tue, 29 │ 2026-12-30 10:32:53 │
│          │         │          │                        │ Dec 2026 09:30:00 +0000 Subject:      │                     │
│          │         │          │                        │ Project Zephyr Launch Readiness       │                     │
│          │         │          │                        │ Project Zephyr…                       │                     │
│ ee96c67b │ created │ email    │ synthetic_mail.mbox    │ From: receipts@example.test Date:     │ 2026-12-30 10:32:53 │
│          │         │          │                        │ Tue, 29 Dec 2026 10:15:00 +0000       │                     │
│          │         │          │                        │ Subject: Unrelated Personal Receipt…  │                     │
│ ec2fe41e │ created │ calendar │ synthetic_calendar.ics │ SUMMARY: Project Zephyr Architecture  │ 2026-12-30 10:32:53 │
│          │         │          │                        │ Review DTSTART: 2027-01-15T10:00:00   │                     │
│          │         │          │                        │ DTEND: 2027-01-15T11:00:00            │                     │
│          │         │          │                        │ ATTENDEES:…                           │                     │
│ f1e96984 │ created │ calendar │ synthetic_calendar.ics │ SUMMARY: Private Dentist Visit        │ 2026-12-30 10:32:53 │
│          │         │          │                        │ REJECT_CAL_CANARY_7742 DTSTART:       │                     │
│          │         │          │                        │ 2027-01-16T15:00:00 DTEND:            │                     │
│          │         │          │                        │ 2027-01-16T16:00:00 ATTENDEES:        │                     │
└──────────┴─────────┴──────────┴────────────────────────┴───────────────────────────────────────┴─────────────────────┘

$ upii search Project Zephyr
No UPII memory found in this folder.
  Run upii ingest <path> to create one.

--- Step 4: Verify idempotent re-capture (0 duplicates) ---
$ upii sources capture
email: staged 0 new item(s) into the approval inbox (not searchable until approved).
calendar: staged 0 new item(s) into the approval inbox (not searchable until approved).

--- Step 5: Approve one email + one calendar event -> searchable ---
$ upii inbox --approve e451b9f6
Approving staged content: /tmp/upii-t2m1-demo-y9_u8jib/fixtures/synthetic_mail.mbox
Promoted to long-term memory (1 chunk(s))

$ upii inbox --approve ec2fe41e
Approving staged content: /tmp/upii-t2m1-demo-y9_u8jib/fixtures/synthetic_calendar.ics
Promoted to long-term memory (1 chunk(s))

$ upii search Project Zephyr
Searching for: 'Project Zephyr' (Time: None)

1. 96271b727c6778d590d1d13068621a70ba4a8cdea604bb732e30080c8d49fe12 (Score: N/A)
...SUMMARY: Project Zephyr Architecture Review
DTSTART: 2027-01-15T10:00:00
DTEND: 2027-01-15T11:00:00
ATTENDEES: mailto:priya@example.test...

2. e404430257bf8b71809064b890bd07fec0f6eca832e0a671df9513bc76e2114c (Score: N/A)
...From: alex@example.test
Date: Tue, 29 Dec 2026 09:30:00 +0000
Subject: Project Zephyr Launch Readiness

Project Zephyr pilot deployment is locked for 14 January 2027. Backup phone [PHONE_REDACTED] and portal 
[URL_REDACTED]...

--- Step 6: Reject one email + one calendar event -> purged ---
$ upii inbox --reject ee96c67b
Rejected synthetic_mail.mbox (staged content purged; kept for audit, not in LTM).

$ upii inbox --reject f1e96984
Rejected synthetic_calendar.ics (staged content purged; kept for audit, not in LTM).

Verified: rejected email and calendar canaries are absent from staging.db bytes.

$ upii inbox --all
Ambient Inbox (All)                                                   
┏━━━━━━━━━━┳━━━━━━━━━┳━━━━━━━━━━┳━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━┓
┃ ID       ┃ Type    ┃ Source   ┃ Status   ┃ File                   ┃ Preview                    ┃ Time                ┃
┡━━━━━━━━━━╇━━━━━━━━━╇━━━━━━━━━━╇━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━┩
│ e451b9f6 │ created │ email    │ approved │ synthetic_mail.mbox    │ From: alex@example.test    │ 2026-12-30 10:32:53 │
│          │         │          │          │                        │ Date: Tue, 29 Dec 2026     │                     │
│          │         │          │          │                        │ 09:30:00 +0000 Subject:    │                     │
│          │         │          │          │                        │ Project Zephyr Launch      │                     │
│          │         │          │          │                        │ Readiness Project Zephyr…  │                     │
│ ee96c67b │ created │ email    │ rejected │ synthetic_mail.mbox    │                            │ 2026-12-30 10:32:53 │
│ ec2fe41e │ created │ calendar │ approved │ synthetic_calendar.ics │ SUMMARY: Project Zephyr    │ 2026-12-30 10:32:53 │
│          │         │          │          │                        │ Architecture Review        │                     │
│          │         │          │          │                        │ DTSTART:                   │                     │
│          │         │          │          │                        │ 2027-01-15T10:00:00 DTEND: │                     │
│          │         │          │          │                        │ 2027-01-15T11:00:00        │                     │
│          │         │          │          │                        │ ATTENDEES:…                │                     │
│ f1e96984 │ created │ calendar │ rejected │ synthetic_calendar.ics │                            │ 2026-12-30 10:32:53 │
└──────────┴─────────┴──────────┴──────────┴────────────────────────┴────────────────────────────┴─────────────────────┘

--- Step 7: Revoke consent (disable) & inspect audit trail ---
$ upii sources disable email
Disabled email

$ upii sources disable calendar
Disabled calendar

$ upii sources capture
Source 'email' is disabled (consent off). Nothing captured.
Source 'calendar' is disabled (consent off). Nothing captured.
No capture sources enabled. Run 'upii sources enable <name> --path <path>' first.

$ upii sources audit
Passive Ingestion Audit Log                                               
┏━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━┳━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┓
┃ Time                ┃ Source   ┃ Action  ┃ Details                                                                   ┃
┡━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━╇━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┩
│ 2026-12-30 10:33:18 │ calendar │ disable │ {"status": "stopped"}                                                     │
│ 2026-12-30 10:33:17 │ email    │ disable │ {"status": "stopped"}                                                     │
│ 2026-12-30 10:33:17 │ inbox    │ reject  │ {"event_id": "f1e96984-a86d-4e8e-bfd6-10d6b5dae3d5", "file_path":         │
│                     │          │         │ "/tmp/upii-t2m1-demo-y9_u8jib/fixtures/synthetic_calendar.ics"}           │
│ 2026-12-30 10:33:17 │ inbox    │ reject  │ {"event_id": "ee96c67b-b79b-4b52-a78c-116079703f0f", "file_path":         │
│                     │          │         │ "/tmp/upii-t2m1-demo-y9_u8jib/fixtures/synthetic_mail.mbox"}              │
│ 2026-12-30 10:33:08 │ inbox    │ approve │ {"event_id": "ec2fe41e-c8e1-436a-a555-a16ddaf5a9ef", "file_path":         │
│                     │          │         │ "/tmp/upii-t2m1-demo-y9_u8jib/fixtures/synthetic_calendar.ics", "chunks": │
│                     │          │         │ 1, "tasks": 0, "calendar_event_id": "ical-b358649e3717c11c"}              │
│ 2026-12-30 10:33:00 │ inbox    │ approve │ {"event_id": "e451b9f6-cb0b-4076-a969-bbe1da671660", "file_path":         │
│                     │          │         │ "/tmp/upii-t2m1-demo-y9_u8jib/fixtures/synthetic_mail.mbox", "chunks": 1, │
│                     │          │         │ "tasks": 0}                                                               │
│ 2026-12-30 10:32:53 │ calendar │ capture │ {"file_path":                                                             │
│                     │          │         │ "/tmp/upii-t2m1-demo-y9_u8jib/fixtures/synthetic_calendar.ics", "events": │
│                     │          │         │ 2}                                                                        │
│ 2026-12-30 10:32:53 │ email    │ capture │ {"file_path":                                                             │
│                     │          │         │ "/tmp/upii-t2m1-demo-y9_u8jib/fixtures/synthetic_mail.mbox",              │
│                     │          │         │ "message_id": "personal-receipt-002@example.test", "hash": "501dae7b"}    │
│ 2026-12-30 10:32:53 │ email    │ capture │ {"file_path":                                                             │
│                     │          │         │ "/tmp/upii-t2m1-demo-y9_u8jib/fixtures/synthetic_mail.mbox",              │
│                     │          │         │ "message_id": "zephyr-launch-001@example.test", "hash": "0f53a074"}       │
│ 2026-12-30 10:32:53 │ calendar │ enable  │ {"status": "started"}                                                     │
│ 2026-12-30 10:32:53 │ email    │ enable  │ {"status": "started"}                                                     │
└─────────────────────┴──────────┴─────────┴───────────────────────────────────────────────────────────────────────────┘

========================================================================
DEMO PASSED: All consent, isolation, approval, purge, and audit checks verified.
========================================================================
```
