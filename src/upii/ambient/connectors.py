"""Consent-gated ambient connectors (mail and calendar) routing to the approval inbox.

Both connectors are disabled by default in SourceRegistry. Capturing while
disabled is a strict no-op (nothing is parsed, staged, or written to disk).
When enabled, captures land in staging.db only and never touch durable
memory (upii.db / LanceDB) until explicitly approved through `upii inbox`.
"""
import hashlib
import os
from typing import Any, Dict, Iterable, List, Optional

from upii.ambient.calendar_connector import CalendarConnector
from upii.ambient.email_connector import EmailConnector
from upii.ambient.sources import Source, registry
from upii.ambient.storage import StagingDB
from upii.core.logger import logger


def _normalize_paths(raw: Any) -> List[str]:
    if not raw:
        return []
    items = [raw] if isinstance(raw, str) else list(raw)
    out: List[str] = []
    for p in items:
        if p:
            ap = os.path.abspath(str(p))
            if ap not in out:
                out.append(ap)
    return out


def _iter_matching_files(paths: Iterable[str], extensions: tuple) -> List[str]:
    found: List[str] = []
    seen = set()
    for raw in paths:
        if not raw:
            continue
        p = os.path.abspath(raw)
        if os.path.isfile(p):
            if p.lower().endswith(extensions) and p not in seen:
                seen.add(p)
                found.append(p)
        elif os.path.isdir(p):
            for root, _, files in os.walk(p):
                for fname in sorted(files):
                    if fname.startswith((".", "~", "$")):
                        continue
                    if fname.lower().endswith(extensions):
                        ap = os.path.join(root, fname)
                        if ap not in seen:
                            seen.add(ap)
                            found.append(ap)
    return sorted(found)


class EmailSource(Source):
    """Consent-gated local mail (.mbox, .eml) ambient connector."""

    EXTENSIONS = (".mbox", ".eml")

    def __init__(self):
        super().__init__(
            "email",
            "Consent-gated local mail (.mbox, .eml) capture to the approval inbox.",
        )
        self.paths: List[str] = []

    def configure(self, new_config: Dict[str, Any]):
        """Update configuration. Replace the list with normalized paths if supplied, then append any new entries from path, using absolute paths without duplicates."""
        super().configure(new_config)
        merged = list(self.paths)
        if "paths" in new_config:
            merged = _normalize_paths(new_config["paths"])
        if "path" in new_config:
            for p in _normalize_paths(new_config["path"]):
                if p not in merged:
                    merged.append(p)
        self.paths = merged
        self.config["paths"] = list(self.paths)

    def start(self):
        """Mark this source as running. Explicit capture still requires registry consent."""
        self.is_running = True
        logger.info("EmailSource enabled.")

    def stop(self):
        """Clear the running flag. This does not revoke registry consent or prevent explicit capture."""
        self.is_running = False
        logger.info("EmailSource disabled.")

    def capture(self, paths: Optional[List[str]] = None) -> int:
        """Capture mail files into staging.db if and only if consent is enabled.

        Returns the number of newly staged messages (idempotent on re-capture).
        """
        if not registry.is_enabled(self.name):
            logger.info("EmailSource capture skipped: consent is disabled.")
            return 0

        target_paths = _normalize_paths(paths) if paths else list(self.paths)
        files = _iter_matching_files(target_paths, self.EXTENSIONS)
        if not files:
            return 0

        stg = StagingDB()
        stg.init_db()
        staged_count = 0

        for file_path in files:
            parser = (
                EmailConnector.parse_mbox
                if file_path.lower().endswith(".mbox")
                else EmailConnector.parse_eml
            )
            for email_data in parser(file_path):
                raw_content = email_data.get('content') or ''
                if raw_content.startswith('From:') and 'Subject:' in raw_content[:300]:
                    content = raw_content
                else:
                    content = chr(10).join([
                        f"Subject: {email_data['title']}",
                        f"From: {email_data['sender']}",
                        f"Date: {email_data['date']}",
                        '',
                        raw_content,
                    ])
                content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
                if stg.has_staged_content(file_path, content_hash):
                    continue

                msg_key = (
                    (email_data.get("email_id") or "").strip().strip("<>")
                    or content_hash[:16]
                )
                meta = {
                    "source_type": "email",
                    "sender": email_data.get("sender", ""),
                    "subject": email_data.get("title", "No Subject"),
                    "date": email_data.get("date", ""),
                    "message_id": msg_key,
                }
                stg.add_event_with_staging_doc(
                    "created", file_path, content, content_hash, meta
                )
                stg.log_audit(
                    self.name,
                    "capture",
                    {
                        "file_path": file_path,
                        "message_id": msg_key,
                        "hash": content_hash[:8],
                    },
                )
                staged_count += 1

        return staged_count


class CalendarSource(Source):
    """Consent-gated local calendar (.ics) ambient connector."""

    EXTENSIONS = (".ics",)

    def __init__(self):
        super().__init__(
            "calendar",
            "Consent-gated local calendar (.ics) capture to the approval inbox.",
        )
        self.paths: List[str] = []

    def configure(self, new_config: Dict[str, Any]):
        """Update configuration. Replace the list with normalized paths if supplied, then append any new entries from path, using absolute paths without duplicates."""
        super().configure(new_config)
        merged = list(self.paths)
        if "paths" in new_config:
            merged = _normalize_paths(new_config["paths"])
        if "path" in new_config:
            for p in _normalize_paths(new_config["path"]):
                if p not in merged:
                    merged.append(p)
        self.paths = merged
        self.config["paths"] = list(self.paths)

    def start(self):
        """Mark this source as running. Explicit capture still requires registry consent."""
        self.is_running = True
        logger.info("CalendarSource enabled.")

    def stop(self):
        """Clear the running flag. This does not revoke registry consent or prevent explicit capture."""
        self.is_running = False
        logger.info("CalendarSource disabled.")

    def capture(self, paths: Optional[List[str]] = None) -> int:
        """Capture .ics files into staging.db if and only if consent is enabled.

        Returns the number of newly staged events (idempotent on re-capture).
        """
        if not registry.is_enabled(self.name):
            logger.info("CalendarSource capture skipped: consent is disabled.")
            return 0

        target_paths = _normalize_paths(paths) if paths else list(self.paths)
        files = _iter_matching_files(target_paths, self.EXTENSIONS)
        if not files:
            return 0

        connector = CalendarConnector()
        stg = StagingDB()
        stg.init_db()
        staged_count = 0

        for file_path in files:
            n = connector.process_file(file_path)
            if n > 0:
                stg.log_audit(
                    self.name,
                    "capture",
                    {"file_path": file_path, "events": n},
                )
                staged_count += n

        return staged_count


def register_connectors() -> None:
    """Ensure the real consent-gated email and calendar sources are registered."""
    if "email" not in registry.sources:
        registry.register(EmailSource())
    if "calendar" not in registry.sources:
        registry.register(CalendarSource())
