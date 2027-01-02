"""iCalendar (.ics) parser that extracts event metadata. Events are staged to the approval inbox by default; direct_write=True skips the inbox."""

import os
import re
import datetime
import uuid
import warnings
from typing import List, Dict, Generator, Optional
from upii.core.logger import logger
from upii.ambient.storage import StagingDB


def _fold_join(text: str) -> str:
    """RFC 5545 fold-join: remove CRLF + leading whitespace (space or tab).

    The line continuation character in iCal is a CRLF followed by a single
    whitespace — it must be *removed*, not replaced with a space.
    """
    return re.sub(r"\r?\n[ \t]+", "", text)


class CalendarConnector:
    """
    Parses .ics files and extracts event metadata.
    Keeps: SUMMARY, DTSTART, DTEND, ATTENDEE (plus UID and TZID as technical ids).
    Drops: LOCATION, DESCRIPTION, ATTACH (no durable write of those fields).

    By default every parsed event goes to staging.db and waits in the approval inbox;
    approving it (upii.ambient.inbox.approve_event) writes it to upii.db. Only
    ``direct_write=True`` writes events straight to upii.db, skipping the inbox.
    ``staging_mode`` is a deprecated alias kept for old callers: ``True`` is the default
    behaviour, ``False`` raises ValueError (use ``direct_write=True``).
    """

    def __init__(self, staging_mode: Optional[bool] = None, *, direct_write: bool = False):
        if staging_mode is not None:
            if not staging_mode:
                raise ValueError(
                    "CalendarConnector(staging_mode=False) no longer writes directly to upii.db. "
                    "Pass direct_write=True to skip the approval inbox."
                )
            if direct_write:
                raise ValueError("staging_mode=True and direct_write=True contradict each other.")
            warnings.warn(
                "CalendarConnector(staging_mode=True) is deprecated: staging is the default.",
                DeprecationWarning,
                stacklevel=2,
            )
        self.direct_write = bool(direct_write)
        # Opened on the first staged event, so constructing a connector writes nothing.
        self._staging: Optional[StagingDB] = None

    def _staging_db(self) -> StagingDB:
        if self._staging is None:
            self._staging = StagingDB()
            self._staging.init_db()
        return self._staging

    def process_file(self, file_path: str) -> int:
        """Parses an ICS file and stages its events (or writes them, with direct_write).
        Returns the number of events handled."""
        if not os.path.exists(file_path):
            logger.error(f"Calendar file not found: {file_path}")
            return 0

        count = 0
        try:
            with open(file_path, "r", encoding="utf-8") as f:
                content = f.read()

            events = self._parse_ics(content)

            for event in events:
                event["source_file"] = os.path.basename(file_path)
                if self.direct_write:
                    from upii.storage.db import DB

                    db = DB()
                    db.init_db()
                    db.add_calendar_event(event)
                    count += 1
                else:
                    if self._route_to_staging(event, file_path):
                        count += 1

            logger.info(f"Parsed {count} calendar events from {file_path}")
        except Exception as e:
            logger.error(f"Failed to process calendar {file_path}: {e}")

        return count

    def _route_to_staging(self, event: Dict, file_path: str) -> bool:
        """Write a parsed calendar event to the staging inbox instead of LTM.

        Returns True if newly staged, False if an identical (file_path, content_hash)
        was already staged (idempotent re-capture).
        """
        staging = self._staging_db()
        participants = list(event.get("participants", []))
        attendees_str = ", ".join(participants)
        meta = {
            "summary": event["title"],
            "start_time": str(event["start_time"]),
            "end_time": str(event["end_time"]) if event["end_time"] else "",
            # A list, so approval rebuilds the participants exactly (a name may contain ", ").
            "attendees": participants,
            "ical_uid": event.get("ical_uid", ""),
            "source_type": "calendar",
        }
        content = (
            f"SUMMARY: {meta['summary']}\n"
            f"DTSTART: {meta['start_time']}\n"
            f"DTEND: {meta['end_time']}\n"
            f"ATTENDEES: {attendees_str}"
        )
        content_hash = __import__("hashlib").sha256(
            content.encode("utf-8")
        ).hexdigest()
        if staging.has_staged_content(file_path, content_hash):
            return False
        # The event and its content in one transaction, so the inbox can never see (and
        # approve or reject) an event whose content is not written yet.
        staging.add_event_with_staging_doc(
            "created", file_path, content, content_hash, meta
        )
        return True

    def parse_to_items(self, file_path: str) -> List[Dict]:
        """Parse but don't write — returns list of item dicts for testing."""
        if not os.path.exists(file_path):
            logger.error(f"Calendar file not found: {file_path}")
            return []
        with open(file_path, "r", encoding="utf-8") as f:
            content = f.read()
        return self._parse_ics(content)

    def _parse_ics(self, content: str) -> List[Dict]:
        """
        Robust ICS parser for Apple / Google / Outlook exports.
        Keeps SUMMARY, DTSTART, DTEND, ATTENDEE.
        Drops LOCATION, DESCRIPTION, ATTACH (and VFREEBUSY metadata).
        Supports RFC 5545 line folding and TZID params.
        """
        content = _fold_join(content)

        events: List[Dict] = []
        raw_events = re.findall(r"BEGIN:VEVENT(.*?)END:VEVENT", content, re.DOTALL)

        for raw in raw_events:
            evt = self._extract_event(raw)
            if evt and evt.get("start_time"):
                events.append(evt)

        # Skip VFREEBUSY blocks entirely — they carry no event title or date.
        return events

    @staticmethod
    def _extract_event(raw: str) -> Optional[Dict]:
        """Extract a single event dict from an unfolded VEVENT block."""
        # SUMMARY (first occurrence wins).
        summary_match = re.search(r"SUMMARY:(.*)", raw)
        title = summary_match.group(1).strip() if summary_match else "Untitled Event"

        # LOCATION, DESCRIPTION and ATTACH are never read, so they never reach
        # staging or durable memory.

        # DTSTART with optional TZID param.
        start_info = CalendarConnector._parse_dt(raw, "DTSTART")
        if not start_info:
            return None
        dtstart, tzid_start = start_info

        # DTEND (default to dtstart).
        end_info = CalendarConnector._parse_dt(raw, "DTEND")
        dtend, tzid_end = (end_info or (dtstart, tzid_start))

        # ATTENDEE — extract CN and/or mailto.
        attendees: List[str] = []

        # Reassemble original unfolded lines so the per-line parser below works.
        unfolded_lines: List[str] = []
        for line in raw.split("\n"):
            if not line:
                continue
            # Known ICS property names signal a new logical line.
            KNOWN_PROPS = (
                "DTSTART", "DTEND", "SUMMARY", "DESCRIPTION", "LOCATION",
                "ATTENDEE", "ORGANIZER", "UID", "CATEGORIES", "STATUS",
                "TRANSP", "CREATED", "LAST-MODIFIED", "SEQ", "RRULE",
                "RDATE", "EXDATE", "RELATIONSHIP", "RESOURCE",
            )
            if any(line.upper().startswith(prop) for prop in KNOWN_PROPS):
                unfolded_lines.append(line)
            elif unfolded_lines:
                unfolded_lines[-1] += line.strip()

        for line in unfolded_lines:
            if not line.upper().startswith("ATTENDEE"):
                continue
            # Parse the ATTENDEE line which may be on one or multiple logical lines.
            # Format: ATTENDEE;CN=Name:mailto:user@example.com
            # Split params (before first colon) from value (after).
            colon_idx = line.find(":")
            params_str = line[:colon_idx] if colon_idx >= 0 else line
            value = line[colon_idx + 1:].strip() if colon_idx >= 0 else ""

            parts: Dict[str, str] = {}
            for token in re.findall(r"([^=;,]+)=?([^,;]*)", params_str):
                k = token[0].strip().upper()
                v = token[1].strip().strip('"')
                if k:
                    parts[k] = v

            mail = parts.get("MAILTO", "")
            cn = parts.get("CN", "")
            if not mail and value:
                # Value might be a bare email like mailto:user@example.com
                mail_match = re.search(r"mailto:(.+)", value, re.I)
                if mail_match:
                    mail = mail_match.group(1)

            entry = f"mailto:{mail}" if mail else cn
            if entry and entry not in attendees:
                attendees.append(entry)

        # iCalUID for idempotent re-ingest.
        uid_match = re.search(r"UID:(.*)", raw)
        ical_uid = uid_match.group(1).strip() if uid_match else ""

        return {
            "event_id": CalendarConnector._make_event_id(title, dtstart),
            "ical_uid": ical_uid,
            "title": title,
            "start_time": dtstart,
            "end_time": dtend if isinstance(dtend, str) else None,
            "participants": attendees,
            "tzid_start": tzid_start,
            "tzid_end": tzid_end,
        }

    @staticmethod
    def _make_event_id(title: str, start: str) -> str:
        """Deterministic ID derived from content — no uuid.uuid4()."""
        seed = f"{title}|{start}"
        h = __import__("hashlib").sha256(seed.encode("utf-8")).hexdigest()[:16]
        return f"ical-{h}"

    @staticmethod
    def _parse_dt(raw: str, key: str):
        """Return (iso_string, tzid_or_None) for the first DT<key> occurrence."""
        m = re.search(
            rf"{key}((?:;[^\r\n]*)?):(\d{{8}}(?:T\d{{6}}Z?)?\d{{0,6}})", raw,
        )
        if not m:
            return None, None

        param_block = m.group(1)
        tz_m = re.search(r"TZID=([^:\r\n]+)", param_block)
        tzid = tz_m.group(1) if tz_m else None

        return CalendarConnector._to_iso(m.group(2)), tzid

    @staticmethod
    def _to_iso(date_str: str) -> str:
        """Convert YYYYMMDD[T]HHMMSS[Z] to ISO8601 string."""
        if "T" in date_str:
            clean = date_str.replace("Z", "")
            return (
                f"{clean[:4]}-{clean[4:6]}-{clean[6:8]}"
                f"T{clean[9:11]}:{clean[11:13]}:{clean[13:]}"
            )
        return f"{date_str[:4]}-{date_str[4:6]}-{date_str[6:]}T00:00:00"


def promote_staged_event(metadata: Dict, file_path: str, db) -> str:
    """Write an approved staged calendar event to upii.db (calendar_events).

    Builds exactly the row a direct write (direct_write=True) of the same event would
    write: the same deterministic event id, so approving twice (or staging the same file
    twice) replaces the row instead of adding one. Nothing is filled in that a direct write
    would not have: an event with no end time is passed on with end_time None, and, like a
    direct write, fails on calendar_events' NOT NULL constraint and stores no row.
    Returns the event id.
    """
    title = metadata.get("summary", "Untitled Event")
    start = metadata.get("start_time") or ""
    attendees = metadata.get("attendees") or []
    if isinstance(attendees, str):
        # Items staged before attendees were kept as a list: a comma-joined string.
        attendees = [a for a in attendees.split(", ") if a]
    event = {
        "event_id": CalendarConnector._make_event_id(title, start),
        "title": title,
        "start_time": start,
        "end_time": metadata.get("end_time") or None,
        "participants": list(attendees),
        "source_file": os.path.basename(file_path),
    }
    return db.add_calendar_event(event)
