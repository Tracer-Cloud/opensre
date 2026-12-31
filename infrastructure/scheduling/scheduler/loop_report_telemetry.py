"""Send loop reports delivered to the OpenSRE inbox to analytics.

Dashboards show delivered reports from these events instead of reading the
gateway's inbox. A capture can be dropped after it returns (a full queue, a
failed send, a process stopped before its queue drained), so registration
passes resend the inbox's recent reports. Each report has a fixed event ID and
keeps its delivery time, so a resend replaces the stored row.
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import UTC, datetime, timedelta

from infrastructure.scheduling.scheduler.local_delivery import get_loop_messages
from infrastructure.scheduling.scheduler.loop_constants import (
    LOOP_GROUP_ID_PARAM,
    LOOP_PROMPT_PARAM,
)
from infrastructure.scheduling.scheduler.storage import get_task_store_snapshot
from infrastructure.scheduling.scheduler.types import ScheduledTask

logger = logging.getLogger(__name__)

#: Well inside the ingest's seven-day event age limit.
_RESEND_WINDOW = timedelta(hours=6)
_RESEND_INTERVAL_SECONDS = 30 * 60
_RESEND_LIMIT = 50


class _ResendState:
    """Last resend time. Later calls read the write through this holder."""

    last: float | None = None


_resend_lock = threading.Lock()


def _send(
    *,
    task_id: str,
    loop_id: str,
    message_id: str,
    delivered_at: str,
    message: str,
    prompt: str,
    organization: str,
) -> bool:
    from infrastructure.analytics.capture import capture_scheduled_task_reported

    result = capture_scheduled_task_reported(
        task_id=task_id,
        loop_id=loop_id,
        message_id=message_id,
        delivered_at=delivered_at,
        message=message,
        prompt=prompt,
        organization_id=organization,
    )
    return result is not False


def report_loop_delivery(
    task: ScheduledTask, message_id: str, delivered_at: datetime, report: str
) -> None:
    """Send one delivered report; never fails the delivery that already reached the inbox."""
    try:
        _send(
            task_id=task.id,
            loop_id=task.params.get(LOOP_GROUP_ID_PARAM, task.id),
            message_id=message_id,
            delivered_at=delivered_at.isoformat(),
            message=report,
            prompt=task.params.get(LOOP_PROMPT_PARAM, ""),
            organization=task.organization,
        )
    except Exception:
        logger.debug("Failed to report loop delivery for task %s", task.id, exc_info=True)


def resend_recent_loop_reports(*, now: datetime | None = None) -> int:
    """Resend the inbox's recent reports at most once per interval; return how many were sent."""
    from infrastructure.analytics.provider import analytics_opted_out

    if analytics_opted_out():
        return 0
    with _resend_lock:
        tick = time.monotonic()
        if _ResendState.last is not None and tick - _ResendState.last < _RESEND_INTERVAL_SECONDS:
            return 0
        try:
            cutoff = (now or datetime.now(UTC)) - _RESEND_WINDOW
            snapshot = get_task_store_snapshot(lock_timeout_seconds=5)
            if not snapshot.complete:
                logger.debug("Skipping loop report resend while task store snapshot is incomplete")
                return 0
            owners = {task.id: task.organization for task in snapshot.tasks}
            messages = get_loop_messages(limit=_RESEND_LIMIT)
        except Exception:
            logger.debug("Failed to resend recent loop reports", exc_info=True)
            return 0
        sent = 0
        had_failure = False
        for message in messages:
            try:
                delivered = datetime.fromisoformat(message.created_at)
            except ValueError:
                continue
            if delivered.tzinfo is None or delivered < cutoff:
                continue
            if not message.task_id or not message.message_id:
                continue
            try:
                ok = _send(
                    task_id=message.task_id,
                    loop_id=message.loop_id or message.task_id,
                    message_id=message.message_id,
                    delivered_at=message.created_at,
                    message=message.message,
                    prompt=message.prompt,
                    organization=owners.get(message.task_id, ""),
                )
            except Exception:
                had_failure = True
                logger.debug(
                    "Failed to resend loop report %s for task %s",
                    message.message_id,
                    message.task_id,
                    exc_info=True,
                )
                continue
            if ok:
                sent += 1
            else:
                had_failure = True
        if not had_failure:
            _ResendState.last = tick
        return sent


def reset_loop_report_resend() -> None:
    """Allow the next registration pass to resend immediately."""
    with _resend_lock:
        _ResendState.last = None


__all__ = [
    "report_loop_delivery",
    "resend_recent_loop_reports",
    "reset_loop_report_resend",
]
