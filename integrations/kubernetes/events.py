"""Ordering and timestamps for Kubernetes ``core/v1`` events.

The events list endpoint returns items in storage order, not by recency, and
newer controllers record ``eventTime``/``series`` while leaving the legacy
``firstTimestamp``/``lastTimestamp`` empty. Callers therefore read a bounded
page, order it here by when each event was last seen, and only then truncate,
so the newest warnings are never the ones cut.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any


def _as_datetime(value: object) -> datetime | None:
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def event_last_seen(event: Any) -> datetime | None:
    """When *event* last occurred, from the newest field the server filled in."""
    series = getattr(event, "series", None)
    candidates = (
        getattr(series, "last_observed_time", None) if series is not None else None,
        getattr(event, "last_timestamp", None),
        getattr(event, "event_time", None),
        getattr(event, "first_timestamp", None),
        getattr(getattr(event, "metadata", None), "creation_timestamp", None),
    )
    for candidate in candidates:
        seen = _as_datetime(candidate)
        if seen is not None:
            return seen
    return None


def event_first_seen(event: Any) -> datetime | None:
    """When *event* first occurred, falling back to ``eventTime`` for new-style events."""
    for candidate in (getattr(event, "first_timestamp", None), getattr(event, "event_time", None)):
        seen = _as_datetime(candidate)
        if seen is not None:
            return seen
    return None


def newest_first(events: list[Any]) -> list[Any]:
    """*events* ordered most recently seen first; undated events go last, in input order."""
    _oldest = datetime.min.replace(tzinfo=UTC)
    return sorted(events, key=lambda ev: event_last_seen(ev) or _oldest, reverse=True)


__all__ = ["event_first_seen", "event_last_seen", "newest_first"]
