"""Unit tests for scheduler delivery fan-out exception handling."""

from __future__ import annotations

import pytest

from infrastructure.scheduling.scheduler.delivery_plan import DeliveryPlan, DeliveryTarget
from infrastructure.scheduling.scheduler.fanout import deliver_plan
from infrastructure.scheduling.scheduler.types import (
    DeliveryStatus,
    Provider,
    ScheduledTask,
    TaskKind,
)


def _target(provider: Provider, chat_id: str) -> DeliveryTarget:
    task = ScheduledTask(
        id="t1",
        kind=TaskKind.MANUAL_LOOP,
        cron="0 9 * * *",
        provider=provider,
        chat_id=chat_id,
    )
    return DeliveryTarget(provider=provider, chat_id=chat_id, task=task)


@pytest.mark.parametrize("fanned_out", [False, True])
def test_single_target_adapter_exception_records_failure_without_retry(
    fanned_out: bool,
) -> None:
    calls = 0

    def boom(_target: DeliveryTarget, _message: str) -> tuple[bool, str, str]:
        nonlocal calls
        calls += 1
        raise RuntimeError("boom")

    target = _target(Provider.SLACK, "C1")
    plan = DeliveryPlan(targets=(target,), fanned_out=fanned_out)

    result = deliver_plan(plan, "hello", boom)

    assert calls == 1
    assert result.status is DeliveryStatus.FAILED
    assert len(result.outcomes) == 1
    assert result.outcomes[0].ok is False
    assert result.outcomes[0].error == "RuntimeError"
    assert result.outcomes[0].attempts == 0


def test_single_target_base_exception_propagates() -> None:
    def interrupt(_target: DeliveryTarget, _message: str) -> tuple[bool, str, str]:
        raise KeyboardInterrupt("stop")

    plan = DeliveryPlan(targets=(_target(Provider.SLACK, "C1"),), fanned_out=False)

    with pytest.raises(KeyboardInterrupt, match="stop"):
        deliver_plan(plan, "hello", interrupt)
