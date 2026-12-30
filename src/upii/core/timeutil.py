"""Timestamp normalisation for document dates and recency scoring.

Every document timestamp that UPII stores for retrieval is kept as a *naive UTC*
datetime (ISO 8601 without an offset). Sources disagree on timezones:

- file modification times and `datetime.now()` are naive local wall-clock time;
- a YAML frontmatter `date` may be a date, a naive datetime, or a datetime with
  an offset (`2026-12-20T10:00:00Z`, `2026-12-21T10:00:00+05:30`).

Mixing naive and aware values makes `now - timestamp` raise `TypeError`, so
ingestion converts every document date to naive UTC once, and recency scoring
compares against the current time in naive UTC.
"""

from datetime import date, datetime, timezone
from typing import Optional, Union

# Recency is scored against this instant when set (naive UTC). The fusion eval pins
# it to the benchmark's anchor date so results do not drift as the calendar moves.
_NOW_OVERRIDE: Optional[datetime] = None


def naive_utc_now() -> datetime:
    """Current time as a naive UTC datetime, or the pinned override."""
    if _NOW_OVERRIDE is not None:
        return _NOW_OVERRIDE
    return datetime.now(timezone.utc).replace(tzinfo=None)


def set_now_override(value: Optional[datetime]) -> None:
    """Pin (or, with `None`, unpin) the instant recency is scored against."""
    global _NOW_OVERRIDE
    if value is not None and value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    _NOW_OVERRIDE = value


def _local_to_naive_utc(dt: datetime) -> datetime:
    # A naive datetime is local wall-clock time; astimezone() attaches the local zone.
    return dt.astimezone(timezone.utc).replace(tzinfo=None)


def document_datetime_to_naive_utc(value: Union[datetime, date, str, None]) -> Optional[datetime]:
    """Normalise a document date from a loader to naive UTC.

    Aware datetimes are converted to UTC. Naive datetimes and plain dates are
    local wall-clock values (file mtimes, date-only frontmatter) and are converted
    from the local zone. Strings are parsed as ISO 8601 (a trailing `Z` is
    accepted). Returns `None` if the value cannot be parsed.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, date):
        dt = datetime(value.year, value.month, value.day)
    else:
        dt = _parse_iso(str(value))
        if dt is None:
            return None
    if dt.tzinfo is not None and dt.utcoffset() is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return _local_to_naive_utc(dt)


def _parse_iso(text: str) -> Optional[datetime]:
    s = text.strip()
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        return None


def stored_timestamp_to_naive_utc(value, *, naive_is_local: bool = False) -> Optional[datetime]:
    """Normalise a timestamp read back from storage to naive UTC.

    Vector-store timestamps written by this version are naive UTC, so a naive
    stored value is taken as UTC. Pass `naive_is_local=True` for sources that
    store naive local wall-clock times (calendar events). Aware values are always
    converted to UTC, which also covers indexes written before timestamps were
    normalised. Returns `None` if the value cannot be parsed.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, date):
        dt = datetime(value.year, value.month, value.day)
    else:
        dt = _parse_iso(str(value))
        if dt is None:
            return None
    if dt.tzinfo is not None and dt.utcoffset() is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    if naive_is_local:
        return _local_to_naive_utc(dt)
    return dt


def stored_timestamp_iso(value) -> Optional[str]:
    """ISO string (naive UTC) for a chunk timestamp about to be written to the vector store."""
    dt = stored_timestamp_to_naive_utc(value)
    return dt.isoformat() if dt is not None else None
