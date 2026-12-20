import os
import sqlite3
import time
import pytest
from upii.ambient.watcher import PollingWatcher
from upii.core.features import features
from upii.ambient.storage import StagingDB


def wait_for(cond, timeout=10.0, interval=0.05):
    deadline = time.monotonic() + timeout
    while True:
        value = cond()
        if value or time.monotonic() >= deadline:
            return value
        time.sleep(interval)


@pytest.fixture
def ambient_env(tmp_path):
    watch_dir = tmp_path / "watch"
    watch_dir.mkdir()
    features.flags["ambient_memory"] = True
    features.flags["watch_paths"] = [str(watch_dir)]
    db_path = tmp_path / "staging.db"
    from upii.core.config import config
    old_path = config.staging_db_path
    config.staging_db_path = str(db_path)
    yield watch_dir, db_path
    features.flags["ambient_memory"] = False
    features.flags["watch_paths"] = []
    config.staging_db_path = old_path


def test_watcher_lifecycle(ambient_env):
    watch_dir, db_path = ambient_env
    watcher = PollingWatcher(interval=0.1)
    watcher.start()
    try:
        test_file = watch_dir / "note.md"
        test_file.write_text("Hello Ambient")
        db = StagingDB()
        events = wait_for(db.get_pending_events)
        assert len(events) >= 1
        assert events[0]['event_type'] == 'created'
        assert events[0]['file_path'] == str(test_file)
    finally:
        watcher.stop()


# ---------------------------------------------------------------------------
# Email connector tests
# ---------------------------------------------------------------------------

_FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "ambient")


def test_email_connector_parse_mbox():
    """parse_mbox yields dicts with expected keys from a synthetic mbox."""
    from upii.ambient.email_connector import EmailConnector

    path = os.path.join(_FIXTURES, "message.mbox")
    items = list(EmailConnector.parse_mbox(path))
    assert len(items) == 1
    item = items[0]
    assert item["title"] == "Project Firewatch kickoff"
    assert "avamills@synthcorp.example.com" in item["sender"]
    assert "From:" in item["content"]
    assert "Subject: Project Firewatch kickoff" in item["content"]
    assert item["source_type"] == "email"


def test_email_connector_parse_eml():
    """parse_eml yields correct data from a synthetic .eml file."""
    from upii.ambient.email_connector import EmailConnector

    path = os.path.join(_FIXTURES, "pii_sample.eml")
    items = list(EmailConnector.parse_eml(path))
    assert len(items) == 1
    item = items[0]
    assert item["title"] == "Vendor contact details"
    assert "carla.singh@synthcorp.example.com" in item["sender"]
    assert "Subject: Vendor contact details" in item["content"]
    assert item["source_type"] == "email"


def test_email_minimises_sensitive_fields():
    """Body with PII patterns gets them redacted."""
    from upii.ambient.email_connector import EmailConnector

    path = os.path.join(_FIXTURES, "pii_sample.eml")
    items = list(EmailConnector.parse_eml(path))
    body = items[0]["content"]
    # Phone numbers → redacted
    assert "+91-987-654-3210" not in body
    assert "[PHONE_REDACTED]" in body
    # Credit-card-like number → redacted
    assert "4111111111111" not in body
    assert "[CARD_REDACTED]" in body
    # Passport/ID → label kept, value redacted
    assert "Passport=[REDACTED]" in body
    # URL → redacted
    assert "[URL_REDACTED]" in body


# ---- Regressions for passport / phone / card fixes (items 1-3) ----

# QA sentences for the passport / national ID / Aadhaar rule. The ID rule on its
# own must leave prose (and anything after it, such as a URL) untouched.
@pytest.mark.parametrize("text", [
    "My passport expired. Meeting at 10:00 tomorrow",
    "Aadhaar mentioned; https://example.com/q",
    "Please bring your passport. Link: https://x.example.com/a",
])
def test_id_rule_leaves_prose_unchanged(text):
    from upii.ambient.email_connector import _redact_id_fields

    assert _redact_id_fields(text) == text


def test_passport_expired_sentence_unchanged_by_full_minimiser():
    from upii.ambient.email_connector import _minimise_sensitive

    text = "My passport expired. Meeting at 10:00 tomorrow"
    assert _minimise_sensitive(text) == text


@pytest.mark.parametrize("text, expected", [
    # The ID rule keeps the text; only the separate URL rule changes the URL.
    ("Aadhaar mentioned; https://example.com/q",
     "Aadhaar mentioned; [URL_REDACTED]"),
    ("Please bring your passport. Link: https://x.example.com/a",
     "Please bring your passport. Link: [URL_REDACTED]"),
])
def test_id_rule_does_not_swallow_url_in_full_minimiser(text, expected):
    from upii.ambient.email_connector import _minimise_sensitive

    assert _minimise_sensitive(text) == expected


@pytest.mark.parametrize("text", [
    "Aadhaar: 1234 5678 9012",
    "Aadhaar: 123456789012",
])
def test_aadhaar_fully_redacted(text):
    from upii.ambient.email_connector import _minimise_sensitive

    assert _minimise_sensitive(text) == "Aadhaar=[REDACTED]"


@pytest.mark.parametrize("text, expected", [
    ("Passport #AB1234567", "Passport=[REDACTED]"),
    ("national_id=1234-5678", "national_id=[REDACTED]"),
])
def test_id_field_hash_and_dashed_values_fully_redacted(text, expected):
    from upii.ambient.email_connector import _minimise_sensitive

    assert _minimise_sensitive(text) == expected


# QA sentences for 7-digit phones: references after a label are not phones.
@pytest.mark.parametrize("text", [
    "Invoice 123-4567",
    "Order 123-4567",
    "Version 123-4567",
    "ID 123-4567",
    "Room 123-4567",
    "ISBN 123-4567",
    "Account no 987-6543",
    "Part number 555-1234",
    "ZIP 12345-6789",
    "ZIP+4 12345-6789",
    "Ref 123-4567",
    "Ticket 123-4567",
    "PO 123-4567",
])
def test_seven_digit_reference_not_redacted(text):
    from upii.ambient.email_connector import _minimise_sensitive

    assert _minimise_sensitive(text) == text


@pytest.mark.parametrize("text, expected", [
    ("8675309", "[PHONE_REDACTED]"),
    ("5550142", "[PHONE_REDACTED]"),
    ("867 5309", "[PHONE_REDACTED]"),
    ("Call me at 555-0142", "Call me at [PHONE_REDACTED]"),
])
def test_seven_digit_phone_redacted(text, expected):
    from upii.ambient.email_connector import _minimise_sensitive

    assert _minimise_sensitive(text) == expected


@pytest.mark.parametrize("text, expected", [
    ("Call +44-20-7946-0958 now", "Call [PHONE_REDACTED] now"),
    ("Call +91-987-654-3210 now", "Call [PHONE_REDACTED] now"),
    ("Call +1 555 867 5309 now", "Call [PHONE_REDACTED] now"),
])
def test_phone_international_fully_redacted(text, expected):
    from upii.ambient.email_connector import _minimise_sensitive

    assert _minimise_sensitive(text) == expected


def test_phone_no_false_positive_on_version():
    """'Version 1.23-4567' must NOT be hit by phone pattern."""
    from upii.ambient.email_connector import _minimise_sensitive

    body = "Please use Version 1.23-4567"
    assert _minimise_sensitive(body) == body


@pytest.mark.parametrize("text, expected", [
    ("Card: 4111-1111-1111-1111 is valid.", "Card: [CARD_REDACTED] is valid."),
    ("Card: 4111111111111111 is valid.", "Card: [CARD_REDACTED] is valid."),
    ("Amex: 3782 822463 10005 is valid.", "Amex: [CARD_REDACTED] is valid."),
])
def test_card_numbers_redacted(text, expected):
    from upii.ambient.email_connector import _minimise_sensitive

    assert _minimise_sensitive(text) == expected


# ---------------------------------------------------------------------------
# Calendar connector tests
# ---------------------------------------------------------------------------

def test_calendar_parser_multiline_summary():
    """Multiline ICS SUMMARY is fold-joined to a single line."""
    from upii.ambient.calendar_connector import CalendarConnector

    cc = CalendarConnector()
    items = cc.parse_to_items(os.path.join(_FIXTURES, "multi.ics"))
    summary_events = [i for i in items if i.get("title", "").startswith("Quarterly Business")]
    assert len(summary_events) == 1
    # RFC 5545 unfolding removes CRLF plus the leading space of the continuation.
    assert summary_events[0]["title"] == "Quarterly Business Review -Finance and Ops Update"


def test_calendar_parser_attendee_with_cn():
    """ATTENDEE lines with CN and mailto are both parsed."""
    from upii.ambient.calendar_connector import CalendarConnector

    cc = CalendarConnector()
    items = cc.parse_to_items(os.path.join(_FIXTURES, "events.ics"))
    sprint_events = [i for i in items if i.get("title") == "Sprint Planning Q1"]
    assert len(sprint_events) == 1
    attendees = sprint_events[0]["participants"]
    assert len(attendees) == 3
    assert any("ava.mills" in a for a in attendees)
    assert any("boris.nadeem" in a for a in attendees)
    assert any("carla.singh" in a for a in attendees)


def test_calendar_parser_tzid():
    """DTSTART;TZID=... preserves timezone info."""
    from upii.ambient.calendar_connector import CalendarConnector

    cc = CalendarConnector()
    items = cc.parse_to_items(os.path.join(_FIXTURES, "events.ics"))
    sprint_events = [i for i in items if i.get("title") == "Sprint Planning Q1"]
    assert len(sprint_events) == 1
    evt = sprint_events[0]
    assert evt["tzid_start"] == "America/New_York"


def test_calendar_parser_value_date():
    """DTSTART;VALUE=DATE: produces an all-day date event."""
    from upii.ambient.calendar_connector import CalendarConnector

    cc = CalendarConnector()
    items = cc.parse_to_items(os.path.join(_FIXTURES, "events.ics"))
    offsite_events = [i for i in items if i.get("title") == "Team Offsite Workshop"]
    assert len(offsite_events) == 1
    evt = offsite_events[0]
    assert evt["start_time"] == "2026-02-01T00:00:00"


def test_calendar_parser_vfreebusy_ignored():
    """VFREEBUSY blocks produce zero events and no orphan rows."""
    from upii.ambient.calendar_connector import CalendarConnector

    cc = CalendarConnector()
    items = cc.parse_to_items(os.path.join(_FIXTURES, "events.ics"))
    fb = [i for i in items if i.get("__type") == "vfreebusy"]
    assert len(fb) == 0
    # No event from events.ics should have an empty title or no start_time.
    for item in items:
        assert item.get("start_time"), f"Orphan without start_time: {item}"


def test_calendar_parser_vfreebusy_staging_no_orphan(tmp_path):
    """Staging (the default) leaves no orphan row for VFREEBUSY blocks."""
    from upii.ambient.calendar_connector import CalendarConnector
    from upii.core.config import config

    staging_path = str(tmp_path / "staging_fb.db")
    old_staging = config.staging_db_path
    config.staging_db_path = staging_path
    try:
        cc = CalendarConnector()
        # Build a mini fixture with ONLY VFREEBUSY
        vfb_ics = (
            "BEGIN:VCALENDAR\r\n"
            "VERSION:2.0\r\n"
            "BEGIN:VFREEBUSY\r\n"
            "DTSTART:20260101T000000Z\r\n"
            "DTEND:20260102T000000Z\r\n"
            "END:VFREEBUSY\r\n"
            "END:VCALENDAR\r\n"
        )
        (tmp_path / "only_fb.ics").write_text(vfb_ics)
        count = cc.process_file(str(tmp_path / "only_fb.ics"))
        assert count == 0  # no events, only VFREEBUSY

        sdb = StagingDB.__new__(StagingDB)
        sdb.db_path = staging_path
        sdb.init_db()
        rows = sdb.get_all_events()
        # No orphan event should exist for a pure VFREEBUSY block.
        vfb_rows = [r for r in rows if "VFREEBUSY" in str(r)]
        assert len(vfb_rows) == 0
    finally:
        config.staging_db_path = old_staging


def test_calendar_drops_description_attach():
    """DESCRIPTION and ATTACH fields are not present in the event dict."""
    from upii.ambient.calendar_connector import CalendarConnector

    cc = CalendarConnector()
    items = cc.parse_to_items(os.path.join(_FIXTURES, "multi.ics"))
    review_events = [i for i in items if i.get("title", "").startswith("Quarterly Business")]
    assert len(review_events) == 1
    evt = review_events[0]
    value_str = str(evt)
    assert "Long description that should be dropped" not in value_str
    assert "https://example.com/report.txt" not in value_str


# ---------------------------------------------------------------------------
# Isolation tests — nothing bypasses staging
# ---------------------------------------------------------------------------

_DURABLE_TABLES = ("calendar_events", "events", "documents")
_STAGING_TABLES = {"events", "staging_docs", "audit_logs"}


def _row_counts(db_file, tables):
    """Rows per table in *db_file*; a missing file or table counts as 0."""
    counts = {t: 0 for t in tables}
    if not os.path.exists(db_file):
        return counts
    conn = sqlite3.connect(db_file)
    try:
        existing = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        for t in tables:
            if t in existing:
                counts[t] = conn.execute(f"SELECT COUNT(*) FROM [{t}]").fetchone()[0]
    finally:
        conn.close()
    return counts


def test_email_no_durable_write_before_approval(tmp_path, monkeypatch):
    """Parsing mail writes nothing to upii.db (config.db_path) or staging.db.

    The email connector only parses. Routing parsed mail through staging is
    decided elsewhere (open consent question), so this test proves the parse
    itself has no side effects.
    """
    from upii.ambient.email_connector import EmailConnector
    from upii.core.config import config

    db_path = str(tmp_path / "upii.db")
    staging_path = str(tmp_path / "staging.db")
    monkeypatch.setattr(config, "db_path", db_path)
    monkeypatch.setattr(config, "staging_db_path", staging_path)

    items = list(EmailConnector.parse_mbox(os.path.join(_FIXTURES, "message.mbox")))
    items += list(EmailConnector.parse_eml(os.path.join(_FIXTURES, "pii_sample.eml")))
    assert len(items) == 2

    assert _row_counts(db_path, _DURABLE_TABLES) == {
        "calendar_events": 0, "events": 0, "documents": 0,
    }
    assert _row_counts(staging_path, _STAGING_TABLES) == {
        "events": 0, "staging_docs": 0, "audit_logs": 0,
    }


def test_calendar_stages_via_sdb(tmp_path, monkeypatch):
    """process_file stages by default: it writes to staging.db and not to upii.db."""
    from upii.ambient.calendar_connector import CalendarConnector
    from upii.core.config import config

    db_path = str(tmp_path / "upii.db")
    staging_path = str(tmp_path / "staging.db")
    monkeypatch.setattr(config, "db_path", db_path)
    monkeypatch.setattr(config, "staging_db_path", staging_path)

    cc = CalendarConnector()
    count = cc.process_file(os.path.join(_FIXTURES, "events.ics"))
    assert count == 3

    conn = sqlite3.connect(staging_path)
    try:
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        conn.close()
    assert _STAGING_TABLES <= tables
    staged = _row_counts(staging_path, _STAGING_TABLES)
    assert staged["events"] == 3
    assert staged["staging_docs"] == 3

    assert _row_counts(db_path, _DURABLE_TABLES) == {
        "calendar_events": 0, "events": 0, "documents": 0,
    }


def test_calendar_staged_content_has_only_documented_fields(tmp_path, monkeypatch):
    """Staged calendar content is SUMMARY, DTSTART, DTEND and ATTENDEES only."""
    import json
    from upii.ambient.calendar_connector import CalendarConnector
    from upii.core.config import config

    staging_path = str(tmp_path / "staging.db")
    monkeypatch.setattr(config, "db_path", str(tmp_path / "upii.db"))
    monkeypatch.setattr(config, "staging_db_path", staging_path)

    CalendarConnector().process_file(os.path.join(_FIXTURES, "events.ics"))

    conn = sqlite3.connect(staging_path)
    try:
        rows = conn.execute("SELECT parsed_content, metadata FROM staging_docs").fetchall()
    finally:
        conn.close()
    assert len(rows) == 3
    for content, metadata in rows:
        keys = [line.split(":", 1)[0] for line in content.split("\n")]
        assert keys == ["SUMMARY", "DTSTART", "DTEND", "ATTENDEES"]
        assert "Room Aldi" not in content
        meta = json.loads(metadata)
        assert set(meta) == {
            "summary", "start_time", "end_time", "attendees", "ical_uid", "source_type",
        }


def test_calendar_event_dict_has_no_location():
    """LOCATION in the source is not carried into the parsed event."""
    from upii.ambient.calendar_connector import CalendarConnector

    items = CalendarConnector().parse_to_items(os.path.join(_FIXTURES, "events.ics"))
    sprint = [i for i in items if i["title"] == "Sprint Planning Q1"]
    assert len(sprint) == 1
    assert "location" not in sprint[0]
    assert "Room Aldi" not in str(sprint[0])


# ---------------------------------------------------------------------------
# Fold-join regression test (item 5)
# ---------------------------------------------------------------------------

def test_fold_join_removes_whitespace():
    """_fold_join must REMOVE CRLF+whitespace, not replace with a space."""
    from upii.ambient.calendar_connector import _fold_join

    # Two lines joined: "Hello\r\n World" → "HelloWorld" (no added space).
    result = _fold_join("Hello\r\n World")
    assert result == "HelloWorld"  # no space inserted
    # The restored multi.ics fold: "Review -" CRLF " Finance and Ops Update".
    text = "Quarterly Business Review -\r\n Finance and Ops Update"
    assert _fold_join(text) == "Quarterly Business Review -Finance and Ops Update"


# ---------------------------------------------------------------------------
# Card-format regression (item 3 continued)
# ---------------------------------------------------------------------------

def test_card_with_spaces_redacted():
    """16-digit card written with spaces must pass Luhn check."""
    from upii.ambient.email_connector import _minimise_sensitive

    body = "Card number: 4111 1111 1111 1111 done."
    assert _minimise_sensitive(body) == "Card number: [CARD_REDACTED] done."


def test_grouped_number_failing_luhn_is_kept():
    """A grouped 16-digit number that fails the Luhn check is not a card."""
    from upii.ambient.email_connector import _minimise_sensitive

    body = "Ref 1234 5678 9012 3456 done."
    assert _minimise_sensitive(body) == body


def test_calendar_staging_mode_is_a_deprecated_alias(tmp_path, monkeypatch):
    """staging_mode=True still stages (with a DeprecationWarning); staging_mode=False
    no longer writes directly and points to direct_write=True."""
    from upii.ambient.calendar_connector import CalendarConnector
    from upii.core.config import config

    db_path = str(tmp_path / "upii.db")
    staging_path = str(tmp_path / "staging.db")
    monkeypatch.setattr(config, "db_path", db_path)
    monkeypatch.setattr(config, "staging_db_path", staging_path)

    with pytest.warns(DeprecationWarning):
        cc = CalendarConnector(staging_mode=True)
    assert cc.process_file(os.path.join(_FIXTURES, "events.ics")) == 3
    assert _row_counts(staging_path, _STAGING_TABLES)["staging_docs"] == 3

    with pytest.raises(ValueError, match="direct_write=True"):
        CalendarConnector(staging_mode=False)
    with pytest.raises(ValueError):
        CalendarConnector(staging_mode=True, direct_write=True)
    assert _row_counts(db_path, _DURABLE_TABLES) == {
        "calendar_events": 0, "events": 0, "documents": 0,
    }
