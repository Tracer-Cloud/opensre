from __future__ import annotations

from typing import Any
from unittest.mock import Mock

import pytest

from core.agent_harness.turns.action_driver import _build_action_agent
from core.agent_harness.turns.headless_adapters import InMemorySessionState


class _SlashTool:
    name = "slash_invoke"


@pytest.mark.parametrize(
    ("message", "agent_tools"),
    [("!echo hello", []), ("/login", [_SlashTool()])],
    ids=["shell", "slash"],
)
def test_explicit_command_calls_get_distinct_ids_across_turns(
    message: str, agent_tools: list[Any]
) -> None:
    def call_id() -> str:
        plan = _build_action_agent(
            message=message,
            session=InMemorySessionState(),
            agent_tools=agent_tools,
            turn_snapshot=None,
            resolved_integrations={},
            llm_factory=Mock(),
            tool_hooks=None,
            tool_resources={},
            observer=None,
            output=Mock(),
        )
        response = plan.llm.invoke([])
        assert response.tool_calls
        return response.tool_calls[0].id

    assert call_id() != call_id()
