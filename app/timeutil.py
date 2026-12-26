"""Time helpers. All business dates (re-attempt windows, 'today', 'tomorrow') are in IST.

IST has no daylight saving, so a fixed +05:30 offset is exact and avoids depending on tzdata
being present in slim container images.
"""

from datetime import UTC, date, datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30), name="IST")


def utcnow() -> datetime:
    return datetime.now(UTC)


def ist_today(now: datetime | None = None) -> date:
    return (now or utcnow()).astimezone(IST).date()


def iso_utc(dt: datetime) -> str:
    """'2026-12-23T08:41:24.752Z' — the TMS timestamp format."""
    return dt.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def as_utc(dt: datetime | None) -> datetime | None:
    """SQLite returns naive datetimes; everything we store is UTC."""
    return dt.replace(tzinfo=UTC) if dt is not None and dt.tzinfo is None else dt


def parse_iso(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))
