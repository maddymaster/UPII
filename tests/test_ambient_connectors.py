"""End-to-end tests for Tranche 2 Milestone 1: consent-gated ambient connectors
(mail .mbox/.eml and calendar .ics) routed through the approval inbox.
"""
import json
import mailbox
import os
import sqlite3
from email.message import EmailMessage
from pathlib import Path

import pytest
from typer.testing import CliRunner

from upii.ambient import connectors, inbox as inbox_ops
from upii.ambient.sources import registry
from upii.ambient.storage import StagingDB
from upii.cli import app
from upii.core.config import config
from upii.storage.db import DB


def _write_synthetic_mbox(path: Path, messages: list) -> Path:
    mbox = mailbox.mbox(str(path))
    try:
        for m in messages:
            msg = EmailMessage()
            msg["Subject"] = m["subject"]
            msg["From"] = m["sender"]
            msg["To"] = "demo-user@example.test"
            msg["Date"] = m.get("date", "Tue, 29 Dec 2026 09:00:00 +0000")
            msg["Message-ID"] = m["message_id"]
            msg.set_content(m["body"])
            mbox.add(msg)
        mbox.flush()
    finally:
        mbox.close()
    return path


def _write_synthetic_ics(path: Path, events: list) -> Path:
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//UPII Synthetic Demo//EN"]
    for ev in events:
        lines += [
            "BEGIN:VEVENT",
            f"UID:{ev['uid']}",
            f"SUMMARY:{ev['summary']}",
            f"DTSTART:{ev['start']}",
            f"DTEND:{ev['end']}",
            f"DESCRIPTION:{ev.get('description', 'Private description must be dropped')}",
            f"LOCATION:{ev.get('location', 'Secret Room 42')}",
        ]
        for att in ev.get("attendees", []):
            lines.append(f"ATTENDEE;CN={att['cn']}:mailto:{att['email']}")
        lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")
    path.write_text("\r\n".join(lines) + "\r\n", encoding="utf-8")
    return path


@pytest.fixture
def connector_env(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setattr(config, "db_path", str(data / "upii.db"))
    monkeypatch.setattr(config, "staging_db_path", str(data / "staging.db"))
    monkeypatch.setattr(config, "vector_store_path", str(data / "vectors"))

    old_sources = dict(registry.sources)
    old_enabled = dict(registry.enabled_state)
    old_configs = dict(registry.source_configs)
    old_cfg_path = registry.config_path

    registry.sources = {}
    registry.enabled_state = {}
    registry.source_configs = {}
    registry.config_path = str(data / "sources.yaml")

    email_src = connectors.EmailSource()
    cal_src = connectors.CalendarSource()
    registry.register(email_src)
    registry.register(cal_src)

    mbox_path = _write_synthetic_mbox(
        tmp_path / "sample.mbox",
        [
            {
                "subject": "Project Zephyr Launch Plan",
                "sender": "alex@example.test",
                "message_id": "<zephyr-001@example.test>",
                "body": (
                    "Zephyr beta rollout is scheduled for 14 January 2027. "
                    "Call me at +1-555-867-5309 or visit https://internal.example.test/secret."
                ),
            },
            {
                "subject": "Confidential Vendor Draft",
                "sender": "billing@example.test",
                "message_id": "<zephyr-002@example.test>",
                "body": "REJECT_CANARY_TOKEN_9941 should be purged on reject.",
            },
        ],
    )
    ics_path = _write_synthetic_ics(
        tmp_path / "sample.ics",
        [
            {
                "uid": "cal-zephyr-review@example.test",
                "summary": "Zephyr Architecture Review",
                "start": "20270115T100000Z",
                "end": "20270115T110000Z",
                "description": "SENSITIVE_DESC_MUST_NOT_APPEAR",
                "location": "SENSITIVE_LOC_MUST_NOT_APPEAR",
                "attendees": [{"cn": "Priya", "email": "priya@example.test"}],
            },
            {
                "uid": "cal-private-dentist@example.test",
                "summary": "Private Dentist Appointment CANARY_CAL_7731",
                "start": "20270116T150000Z",
                "end": "20270116T160000Z",
                "attendees": [],
            },
        ],
    )

    yield {
        "tmp": tmp_path,
        "data": data,
        "email_src": email_src,
        "cal_src": cal_src,
        "mbox": mbox_path,
        "ics": ics_path,
    }

    registry.sources = old_sources
    registry.enabled_state = old_enabled
    registry.source_configs = old_configs
    registry.config_path = old_cfg_path


def test_consent_off_by_default_captures_nothing(connector_env):
    env = connector_env
    assert registry.is_enabled("email") is False
    assert registry.is_enabled("calendar") is False

    assert env["email_src"].capture([str(env["mbox"])]) == 0
    assert env["cal_src"].capture([str(env["ics"])]) == 0
    assert not (env["data"] / "staging.db").exists()
    assert not (env["data"] / "upii.db").exists()


def test_email_and_calendar_stage_isolated_minimised_and_idempotent(connector_env):
    env = connector_env
    registry.configure_source("email", {"paths": [str(env["mbox"])]})
    registry.configure_source("calendar", {"paths": [str(env["ics"])]})
    registry.enable("email")
    registry.enable("calendar")

    assert env["email_src"].capture() == 2
    assert env["cal_src"].capture() == 2

    # Re-capturing unchanged files is strictly idempotent.
    assert env["email_src"].capture() == 0
    assert env["cal_src"].capture() == 0

    stg = StagingDB()
    pending = inbox_ops.list_pending(stg)
    assert len(pending) == 4

    # Durable memory is untouched before approval.
    assert not (env["data"] / "upii.db").exists()
    assert not (env["data"] / "vectors").exists()

    # Verify PII minimisation on staged email and field dropping on staged calendar.
    for ev in pending:
        sdoc = stg.get_staging_doc_by_event(ev["event_id"])
        meta = json.loads(sdoc["metadata"])
        if meta["source_type"] == "email" and "Launch Plan" in sdoc["parsed_content"]:
            assert "+1-555-867-5309" not in sdoc["parsed_content"]
            assert "[PHONE_REDACTED]" in sdoc["parsed_content"]
            assert "https://internal.example.test/secret" not in sdoc["parsed_content"]
            assert "[URL_REDACTED]" in sdoc["parsed_content"]
        if meta["source_type"] == "calendar":
            assert "SENSITIVE_DESC_MUST_NOT_APPEAR" not in sdoc["parsed_content"]
            assert "SENSITIVE_LOC_MUST_NOT_APPEAR" not in sdoc["parsed_content"]


def test_approve_promotes_multi_message_mbox_and_calendar_and_reject_purges(connector_env):
    env = connector_env
    registry.configure_source("email", {"paths": [str(env["mbox"])]})
    registry.configure_source("calendar", {"paths": [str(env["ics"])]})
    registry.enable("email")
    registry.enable("calendar")
    env["email_src"].capture()
    env["cal_src"].capture()

    stg = StagingDB()
    pending = inbox_ops.list_pending(stg)
    approved_ids = []
    rejected_ids = []
    for ev in pending:
        sdoc = stg.get_staging_doc_by_event(ev["event_id"])
        content = sdoc["parsed_content"]
        if "REJECT_CANARY_TOKEN_9941" in content or "CANARY_CAL_7731" in content:
            res = inbox_ops.reject_event(stg, ev)
            assert res.outcome == inbox_ops.REJECTED
            rejected_ids.append(ev["event_id"])
        else:
            res = inbox_ops.approve_event(stg, ev)
            assert res.outcome == inbox_ops.APPROVED
            assert res.chunks >= 1
            approved_ids.append(ev["event_id"])

    assert len(approved_ids) == 2
    assert len(rejected_ids) == 2

    # Rejected items are purged from staging.db (content NULL, metadata stripped, bytes zeroed).
    for eid in rejected_ids:
        sdoc = stg.get_staging_doc_by_event(eid)
        assert sdoc["parsed_content"] is None
        assert sdoc["status"] == "rejected"
        meta = json.loads(sdoc["metadata"])
        assert set(meta.keys()) <= {"source_type"}
    raw_bytes = Path(config.staging_db_path).read_bytes()
    assert b"REJECT_CANARY_TOKEN_9941" not in raw_bytes
    assert b"CANARY_CAL_7731" not in raw_bytes

    # Approved items are in durable memory with distinct source paths; rejected are not.
    db = DB()
    docs = db.list_documents()
    assert len(docs) == 2
    paths = {d["path"] for d in docs}
    assert any(p.endswith("sample.mbox#zephyr-001@example.test") for p in paths)
    assert any("sample.ics#ical-" in p for p in paths)
    assert {d["source_type"] for d in docs} >= {"email"}

    # Re-capturing after approve/reject does NOT re-queue already-reviewed items.
    assert env["email_src"].capture() == 0
    assert env["cal_src"].capture() == 0
    assert inbox_ops.list_pending(stg) == []

    # Approving a second message from the SAME mbox preserves the first message too.
    _write_synthetic_mbox(
        env["mbox"],
        [
            {
                "subject": "Project Zephyr Launch Plan",
                "sender": "alex@example.test",
                "message_id": "<zephyr-001@example.test>",
                "body": (
                    "Zephyr beta rollout is scheduled for 14 January 2027. "
                    "Call me at +1-555-867-5309 or visit https://internal.example.test/secret."
                ),
            },
            {
                "subject": "Zephyr Follow-up Action Items",
                "sender": "alex@example.test",
                "message_id": "<zephyr-003@example.test>",
                "body": "Second approved email from the same mbox.",
            },
        ],
    )
    assert env["email_src"].capture() == 1  # only the new message is staged
    new_pending = inbox_ops.list_pending(stg)
    assert len(new_pending) == 1
    assert inbox_ops.approve_event(stg, new_pending[0]).outcome == inbox_ops.APPROVED
    assert len(db.list_documents()) == 3  # first email + calendar + second email


def test_consent_revocation_stops_capture_and_logs_audit(connector_env):
    env = connector_env
    registry.configure_source("email", {"paths": [str(env["mbox"])]})
    registry.enable("email")
    assert env["email_src"].capture() == 2

    # Revoke consent.
    registry.disable("email")
    assert registry.is_enabled("email") is False

    # Even with a brand-new message in a new mbox, capture must stage 0.
    extra_mbox = _write_synthetic_mbox(
        env["tmp"] / "after_revoke.mbox",
        [{
            "subject": "Should Never Capture",
            "sender": "x@example.test",
            "message_id": "<revoked-1@example.test>",
            "body": "Consent was revoked.",
        }],
    )
    assert env["email_src"].capture([str(extra_mbox)]) == 0

    logs = StagingDB().get_audit_logs()
    actions = [(row["source_name"], row["action"]) for row in logs]
    assert ("email", "enable") in actions
    assert ("email", "capture") in actions
    assert ("email", "disable") in actions


def test_cli_sources_consent_and_capture_lifecycle(connector_env):
    env = connector_env
    runner = CliRunner()

    # 1. Capture while disabled -> refused, nothing staged.
    r1 = runner.invoke(app, ["sources", "capture", "email", "--path", str(env["mbox"])])
    assert r1.exit_code == 0
    assert "disabled" in r1.output.lower()
    assert not (env["data"] / "staging.db").exists()

    # 2. Enable email + calendar with --path.
    r2 = runner.invoke(app, ["sources", "enable", "email", "--path", str(env["mbox"])])
    assert r2.exit_code == 0 and "Enabled email" in r2.output
    r3 = runner.invoke(app, ["sources", "enable", "calendar", "--path", str(env["ics"])])
    assert r3.exit_code == 0 and "Enabled calendar" in r3.output

    # 3. Capture all enabled sources.
    r4 = runner.invoke(app, ["sources", "capture"])
    assert r4.exit_code == 0
    assert "staged 2 new item(s)" in r4.output

    # 4. List shows both enabled and inbox shows 4 pending items.
    r5 = runner.invoke(app, ["sources", "list"])
    assert r5.exit_code == 0 and "email" in r5.output and "calendar" in r5.output
    r6 = runner.invoke(app, ["inbox"])
    assert r6.exit_code == 0 and "email" in r6.output and "calendar" in r6.output

    # 5. Disable email -> subsequent capture refused.
    r7 = runner.invoke(app, ["sources", "disable", "email"])
    assert r7.exit_code == 0 and "Disabled email" in r7.output
    r8 = runner.invoke(app, ["sources", "capture", "email"])
    assert r8.exit_code == 0 and "disabled" in r8.output.lower()

    # 6. Audit log records lifecycle.
    r9 = runner.invoke(app, ["sources", "audit"])
    assert r9.exit_code == 0 and "enable" in r9.output and "disable" in r9.output
