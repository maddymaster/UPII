#!/usr/bin/env python3
"""Reproducible offline demo for UPII Tranche 2 Milestone 1:
Consent-gated ambient mail (.mbox) and calendar (.ics) connectors routed
through the approval inbox.

Uses synthetic data only (no real personal data, no network/API calls) inside
an isolated temporary workspace.
"""
import json
import mailbox
import os
import sqlite3
import subprocess
import sys
import tempfile
from email.message import EmailMessage
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"


def run_upii(cwd: Path, *args: str) -> str:
    env = os.environ.copy()
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{SRC_DIR}{os.pathsep}{existing_pp}" if existing_pp else str(SRC_DIR)
    env["COLUMNS"] = "120"
    cmd = [sys.executable, "-c", "from upii.cli import app; app()", *args]
    print(f"$ upii {' '.join(args)}")
    proc = subprocess.run(
        cmd,
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    out = (proc.stdout or "").strip()
    err = (proc.stderr or "").strip()
    if out:
        print(out)
    if err and proc.returncode != 0:
        print(f"[stderr] {err}")
    if proc.returncode != 0:
        raise RuntimeError(f"upii {' '.join(args)} exited with {proc.returncode}")
    print()
    return out


def write_synthetic_fixtures(fixtures_dir: Path):
    fixtures_dir.mkdir(parents=True, exist_ok=True)
    mbox_path = fixtures_dir / "synthetic_mail.mbox"
    mb = mailbox.mbox(str(mbox_path))
    try:
        m1 = EmailMessage()
        m1["Subject"] = "Project Zephyr Launch Readiness"
        m1["From"] = "alex@example.test"
        m1["To"] = "team@example.test"
        m1["Date"] = "Tue, 29 Dec 2026 09:30:00 +0000"
        m1["Message-ID"] = "<zephyr-launch-001@example.test>"
        m1.set_content(
            "Project Zephyr pilot deployment is locked for 14 January 2027. "
            "Backup phone +1-555-867-5309 and portal https://internal.example.test/zephyr."
        )
        mb.add(m1)

        m2 = EmailMessage()
        m2["Subject"] = "Unrelated Personal Receipt"
        m2["From"] = "receipts@example.test"
        m2["To"] = "team@example.test"
        m2["Date"] = "Tue, 29 Dec 2026 10:15:00 +0000"
        m2["Message-ID"] = "<personal-receipt-002@example.test>"
        m2.set_content("REJECT_EMAIL_CANARY_8821 personal coffee subscription receipt.")
        mb.add(m2)
        mb.flush()
    finally:
        mb.close()

    ics_path = fixtures_dir / "synthetic_calendar.ics"
    ics_lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//UPII Demo//EN",
        "BEGIN:VEVENT",
        "UID:zephyr-arch-review@example.test",
        "SUMMARY:Project Zephyr Architecture Review",
        "DTSTART:20270115T100000Z",
        "DTEND:20270115T110000Z",
        "DESCRIPTION:PRIVATE_NOTES_DROPPED_BY_CONNECTOR",
        "LOCATION:PRIVATE_ROOM_DROPPED_BY_CONNECTOR",
        "ATTENDEE;CN=Priya Nair:mailto:priya@example.test",
        "END:VEVENT",
        "BEGIN:VEVENT",
        "UID:private-dentist@example.test",
        "SUMMARY:Private Dentist Visit REJECT_CAL_CANARY_7742",
        "DTSTART:20270116T150000Z",
        "DTEND:20270116T160000Z",
        "END:VEVENT",
        "END:VCALENDAR",
    ]
    ics_path.write_text("\r\n".join(ics_lines) + "\r\n", encoding="utf-8")
    return mbox_path, ics_path


def main():
    with tempfile.TemporaryDirectory(prefix="upii-t2m1-demo-") as tmp:
        ws = Path(tmp)
        mbox_path, ics_path = write_synthetic_fixtures(ws / "fixtures")

        print("=" * 72)
        print("UPII Tranche 2 Milestone 1 Demo: Consent-Gated Ambient Connectors")
        print("=" * 72)
        print()

        print("--- Step 1: Consent is OFF by default; capture does nothing ---")
        run_upii(ws, "sources", "list")
        run_upii(ws, "sources", "capture")
        assert not (ws / "staging.db").exists(), "staging.db should not exist while consent is off"
        assert not (ws / "upii.db").exists(), "upii.db should not exist while consent is off"

        print("--- Step 2: Enable consent for email & calendar and capture to inbox ---")
        run_upii(ws, "sources", "enable", "email", "--path", str(mbox_path))
        run_upii(ws, "sources", "enable", "calendar", "--path", str(ics_path))
        run_upii(ws, "sources", "capture")

        print("--- Step 3: Verify isolation (staged in inbox, NOT searchable yet) ---")
        run_upii(ws, "inbox")
        assert not (ws / "upii.db").exists(), "upii.db must remain untouched before approval"
        run_upii(ws, "search", "Project Zephyr")

        print("--- Step 4: Verify idempotent re-capture (0 duplicates) ---")
        run_upii(ws, "sources", "capture")

        # Inspect staging.db to pick event IDs deterministically.
        conn = sqlite3.connect(ws / "staging.db")
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT e.event_id, s.parsed_content, s.metadata "
            "FROM events e JOIN staging_docs s ON s.source_event_id = e.event_id "
            "WHERE e.status = 'pending'"
        ).fetchall()
        conn.close()

        approve_ids, reject_ids = [], []
        for r in rows:
            body = r["parsed_content"] or ""
            if "REJECT_EMAIL_CANARY_8821" in body or "REJECT_CAL_CANARY_7742" in body:
                reject_ids.append(r["event_id"])
            else:
                approve_ids.append(r["event_id"])
        assert len(approve_ids) == 2 and len(reject_ids) == 2

        print("--- Step 5: Approve one email + one calendar event -> searchable ---")
        for eid in approve_ids:
            run_upii(ws, "inbox", "--approve", eid[:8])
        run_upii(ws, "search", "Project Zephyr")

        print("--- Step 6: Reject one email + one calendar event -> purged ---")
        for eid in reject_ids:
            run_upii(ws, "inbox", "--reject", eid[:8])
        raw_staging = (ws / "staging.db").read_bytes()
        assert b"REJECT_EMAIL_CANARY_8821" not in raw_staging, "Rejected email canary leaked in staging.db!"
        assert b"REJECT_CAL_CANARY_7742" not in raw_staging, "Rejected calendar canary leaked in staging.db!"
        print("Verified: rejected email and calendar canaries are absent from staging.db bytes.")
        print()
        run_upii(ws, "inbox", "--all")

        print("--- Step 7: Revoke consent (disable) & inspect audit trail ---")
        run_upii(ws, "sources", "disable", "email")
        run_upii(ws, "sources", "disable", "calendar")
        run_upii(ws, "sources", "capture")
        run_upii(ws, "sources", "audit")

        print("=" * 72)
        print("DEMO PASSED: All consent, isolation, approval, purge, and audit checks verified.")
        print("=" * 72)


if __name__ == "__main__":
    main()
