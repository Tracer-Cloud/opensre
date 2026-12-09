"""Time windows shared by the logs, metrics, and traces tools.

Every tool accepts either a relative window (``time_range_minutes`` ending now)
or an absolute one (``start`` and optional ``end``, ISO-8601 or epoch seconds).
An absolute window is what an operator needs to investigate *yesterday 14:05 to
14:20 UTC* across all three tools without widening the search or dropping to
raw SQL; the builders bound both ends so late-arriving telemetry outside the
window is not pulled in.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

_EPOCH_SECONDS = re.compile(r"^\d{10}(?:\.\d+)?$")
_EPOCH_MILLIS = re.compile(r"^\d{13}$")


@dataclass(frozen=True)
class TimeWindow:
    """A half-open ``[start, end)`` window."""

    start: datetime
    end: datetime

    @property
    def exact_seconds(self) -> float:
        """Window length as a float — subsecond windows stay visible to budget math."""
        return (self.end - self.start).total_seconds()

    @property
    def seconds(self) -> int:
        return max(int(self.exact_seconds), 1)

    @property
    def minutes(self) -> float:
        return self.seconds / 60

    def describe(self) -> str:
        return f"{self.start.isoformat(timespec='seconds')} to {self.end.isoformat(timespec='seconds')}"


def parse_instant(value: str | float | int | None) -> datetime | None:
    """Parse epoch seconds/milliseconds or ISO-8601 (``Z`` accepted; naive times are UTC)."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value) / 1000 if value > 1e11 else float(value), tz=UTC)
    text = str(value).strip()
    if not text:
        return None
    if _EPOCH_SECONDS.match(text):
        return datetime.fromtimestamp(float(text), tz=UTC)
    if _EPOCH_MILLIS.match(text):
        return datetime.fromtimestamp(int(text) / 1000, tz=UTC)
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def relative_window(time_range_minutes: int, *, now: datetime | None = None) -> TimeWindow:
    """The last *time_range_minutes* (at least one minute) ending at *now*."""
    end = now or datetime.now(UTC)
    start = end - timedelta(minutes=max(int(time_range_minutes), 1))
    return TimeWindow(start=start, end=end)


def resolve_time_window(
    time_range_minutes: int,
    start: Any = None,
    end: Any = None,
    *,
    now: datetime | None = None,
) -> TimeWindow | str:
    """The window to query, or an error message explaining why the request is inconsistent.

    ``start`` alone means ``[start, now)``; ``end`` without ``start`` is refused
    (there is no sensible lower bound); ``start >= end`` is refused.
    """
    has_start = start not in (None, "")
    has_end = end not in (None, "")
    if not has_start and not has_end:
        return relative_window(time_range_minutes, now=now)
    if has_end and not has_start:
        return "`start` is required when `end` is given."
    start_at = parse_instant(start)
    if start_at is None:
        return f"Could not parse `start` {start!r}; use ISO-8601 (2026-12-08T14:05:00Z) or epoch seconds."
    end_at = parse_instant(end) if has_end else (now or datetime.now(UTC))
    if end_at is None:
        return (
            f"Could not parse `end` {end!r}; use ISO-8601 (2026-12-08T14:20:00Z) or epoch seconds."
        )
    if start_at >= end_at:
        return f"`start` must be before `end` (start {start_at.isoformat(timespec='seconds')}, end {end_at.isoformat(timespec='seconds')})."
    return TimeWindow(start=start_at, end=end_at)


__all__ = ["TimeWindow", "parse_instant", "relative_window", "resolve_time_window"]
