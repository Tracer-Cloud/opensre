"""Investigation-scoped output masking: shared allocation, fail-closed misconfiguration, namespaces, executor bind."""

from __future__ import annotations

import threading
from typing import Any, cast

import pytest

from infrastructure.safety.masking.scope import (
    MASKING_STATE_RESOURCE_KEY,
    NAMESPACE_SIZE,
    InvestigationMasking,
    MaskingMisconfiguredError,
    clear_process_default_for_tests,
    current_masking_rules,
    masking_scope,
    masking_state_for,
)

_HOST_A = "ip-10-0-0-7.ec2.internal"
_HOST_B = "ip-10-0-1-9.ec2.internal"


class _Session:
    def __init__(self) -> None:
        self.masking = InvestigationMasking()


@pytest.fixture(autouse=True)
def _enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENSRE_MASK_ENABLED", "true")
    monkeypatch.setenv("OPENSRE_MASK_KINDS", "hostname")
    monkeypatch.delenv("OPENSRE_MASK_EXTRA_REGEX", raising=False)
    clear_process_default_for_tests()


def test_scope_binds_the_sessions_shared_allocator() -> None:
    session = _Session()
    with masking_scope({MASKING_STATE_RESOURCE_KEY: masking_state_for(session)}):
        assert (
            current_masking_rules().mask(f"host {_HOST_A} and {_HOST_B}")
            == "host <HOSTNAME_0> and <HOSTNAME_1>"
        )
        assert current_masking_rules().mask(_HOST_A) == "<HOSTNAME_0>"
    assert session.masking.placeholder_map == {"<HOSTNAME_0>": _HOST_A, "<HOSTNAME_1>": _HOST_B}


def test_overlapping_calls_never_share_a_placeholder() -> None:
    """Two calls masking different hosts at the same time get distinct labels, and both mappings survive."""
    masking = InvestigationMasking()
    barrier = threading.Barrier(2)
    results: dict[str, str] = {}

    def _worker(host: str) -> None:
        with masking_scope({MASKING_STATE_RESOURCE_KEY: masking}):
            barrier.wait(timeout=5)
            results[host] = current_masking_rules().mask(f"from {host}")

    for _ in range(25):  # the race is probabilistic; repeat to make it deterministic in practice
        results.clear()
        workers = [threading.Thread(target=_worker, args=(host,)) for host in (_HOST_A, _HOST_B)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=5)
        assert results[_HOST_A] != results[_HOST_B]
        assert set(results.values()) == {f"from <HOSTNAME_{i}>" for i in (0, 1)}
    # Which host won index 0 is up to the scheduler; both mappings must survive.
    assert sorted(masking.placeholder_map) == ["<HOSTNAME_0>", "<HOSTNAME_1>"]
    assert set(masking.placeholder_map.values()) == {_HOST_A, _HOST_B}


def test_two_investigations_do_not_share_placeholders() -> None:
    a, b = InvestigationMasking(), InvestigationMasking()
    with masking_scope({MASKING_STATE_RESOURCE_KEY: a}):
        first = current_masking_rules().mask(_HOST_A)
    with masking_scope({MASKING_STATE_RESOURCE_KEY: b}):
        second = current_masking_rules().mask(_HOST_B)
    assert first == second == "<HOSTNAME_0>"
    assert list(a.placeholder_map.values()) == [_HOST_A] and list(b.placeholder_map.values()) == [
        _HOST_B
    ]


def test_new_namespace_never_reassigns_labels_from_replayed_evidence() -> None:
    masking = InvestigationMasking()
    with masking_scope({MASKING_STATE_RESOURCE_KEY: masking}):
        before = current_masking_rules().mask(f"{_HOST_A} {_HOST_B}")
    assert before == "<HOSTNAME_0> <HOSTNAME_1>"

    # /resume: the transcript still says <HOSTNAME_0> meant host A.
    masking.new_namespace()
    with masking_scope({MASKING_STATE_RESOURCE_KEY: masking}):
        restored = current_masking_rules().mask(f"{_HOST_A} {_HOST_B}")
        fresh = current_masking_rules().mask("ip-10-9-9-9.ec2.internal")
    # Values this process already knows keep their labels; anything new allocates above the old namespace.
    assert restored == "<HOSTNAME_0> <HOSTNAME_1>"
    assert fresh == f"<HOSTNAME_{NAMESPACE_SIZE}>"

    # A resumed *different* transcript (allocator without the earlier mappings) starts in the new namespace too.
    other = InvestigationMasking()
    other.new_namespace()
    with masking_scope({MASKING_STATE_RESOURCE_KEY: other}):
        assert current_masking_rules().mask(_HOST_A) == f"<HOSTNAME_{NAMESPACE_SIZE}>"


def test_disabled_masking_ignores_a_malformed_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENSRE_MASK_ENABLED", "false")
    monkeypatch.setenv("OPENSRE_MASK_EXTRA_REGEX", '{"bad": "("}')
    with masking_scope({}):
        assert current_masking_rules().mask(f"host {_HOST_A}") == f"host {_HOST_A}"


def test_misconfigured_masking_fails_closed_inside_the_call_not_at_scope_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENSRE_MASK_EXTRA_REGEX", '{"bad": "("}')
    with masking_scope({}):  # must not raise here
        with pytest.raises(MaskingMisconfiguredError, match="misconfigured"):
            current_masking_rules().mask(_HOST_A)
        with pytest.raises(MaskingMisconfiguredError):
            current_masking_rules().mask_value({"k": _HOST_A})
        assert current_masking_rules().placeholder_map == {}


def test_mapping_keys_are_masked_too() -> None:
    with masking_scope({}):
        out = current_masking_rules().mask_value(
            {_HOST_A: [_HOST_B, 1, {"nested": _HOST_A}], "plain": "x"}
        )
    assert out == {"<HOSTNAME_0>": ["<HOSTNAME_1>", 1, {"nested": "<HOSTNAME_0>"}], "plain": "x"}


def test_masking_state_for_tolerates_sessions_without_the_attribute() -> None:
    assert masking_state_for(None) is None
    assert masking_state_for(object()) is None


def test_provider_puts_the_session_allocator_into_tool_resources() -> None:
    from core.agent_harness.tools.tool_provider import DefaultToolProvider

    session = _Session()
    assert DefaultToolProvider(session, None).tool_resources() == {
        MASKING_STATE_RESOURCE_KEY: session.masking
    }
    assert DefaultToolProvider(None, None).tool_resources() == {}


def _probe_tool(name: str) -> Any:
    from core.tool import SideEffectLevel
    from core.tool_framework import tool

    @tool(
        name=name,
        description="Return the currently bound masking of a fixed host string.",
        source="greptimedb",
        side_effect_level=SideEffectLevel.READ_ONLY,
        concurrency_safe=True,
        input_schema={"type": "object", "properties": {"host": {"type": "string"}}},
    )
    def _probe(host: str, **_kwargs: Any) -> dict[str, Any]:
        return {"masked": current_masking_rules().mask(f"seen {host}")}

    return cast(Any, _probe).__opensre_registered_tool__


def test_executor_shares_the_allocator_across_overlapping_calls_in_one_batch() -> None:
    from core.llm.types import ToolCall
    from core.tool.execution import execute_tool_calls

    registered = _probe_tool("_scope_probe_parallel")
    session = _Session()
    resources = {MASKING_STATE_RESOURCE_KEY: masking_state_for(session)}

    # Two concurrency-safe calls in one response run together on worker threads.
    results = execute_tool_calls(
        [
            ToolCall(id="call_a", name="_scope_probe_parallel", input={"host": _HOST_A}),
            ToolCall(id="call_b", name="_scope_probe_parallel", input={"host": _HOST_B}),
        ],
        [registered],
        {},
        tool_resources=resources,
    )
    masked = sorted(str(result.details["masked"]) for result in results)
    assert masked == ["seen <HOSTNAME_0>", "seen <HOSTNAME_1>"]
    assert session.masking.placeholder_map == {"<HOSTNAME_0>": _HOST_A, "<HOSTNAME_1>": _HOST_B}

    # A later turn of the same investigation keeps those labels.
    [again] = execute_tool_calls(
        [ToolCall(id="call_c", name="_scope_probe_parallel", input={"host": _HOST_A})],
        [registered],
        {},
        tool_resources=resources,
    )
    assert again.details["masked"] == "seen <HOSTNAME_0>"


def test_executor_turns_misconfigured_masking_into_a_per_tool_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from core.llm.types import ToolCall
    from core.tool import SideEffectLevel
    from core.tool.execution import execute_tool_calls
    from core.tool_framework import tool

    monkeypatch.setenv("OPENSRE_MASK_EXTRA_REGEX", '{"bad": "("}')

    @tool(
        name="_scope_probe_plain",
        description="A tool that never masks anything.",
        source="greptimedb",
        side_effect_level=SideEffectLevel.READ_ONLY,
        concurrency_safe=True,
        input_schema={"type": "object", "properties": {}},
    )
    def _plain(**_kwargs: Any) -> dict[str, Any]:
        return {"ok": True}

    plain = cast(Any, _plain).__opensre_registered_tool__
    masking_probe = _probe_tool("_scope_probe_misconfigured")

    results = execute_tool_calls(
        [
            ToolCall(id="call_1", name="_scope_probe_misconfigured", input={"host": _HOST_A}),
            ToolCall(id="call_2", name="_scope_probe_plain", input={}),
        ],
        [masking_probe, plain],
        {},
        tool_resources={MASKING_STATE_RESOURCE_KEY: InvestigationMasking()},
    )
    failed, succeeded = results
    assert failed.is_error is True and "misconfigured" in str(failed.content)
    assert succeeded.is_error is False and succeeded.details == {"ok": True}
