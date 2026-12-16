"""Action-surface helpers backed by the canonical tool registry."""

from __future__ import annotations

import logging
from collections.abc import Iterable
from typing import Any, Protocol

from core.domain.types.tools import ToolSurface
from core.tool.contracts import RegisteredTool
from core.tool.execution import availability_view
from infrastructure.harness_providers import (
    resolve_dynamic_tools,
    resolve_surface_tool_map,
    resolve_surface_tools,
)
from infrastructure.observability.errors.boundary import report_exception

logger = logging.getLogger(__name__)

_ACTION_SESSION_SOURCE = "_action_session"
_SINGLE_TURN_TOOL_SURFACES = (ToolSurface.ACTION, ToolSurface.CHAT)
#: Tools whose broken check was already reported; the checks run on every turn.
_reported_checks: set[str] = set()


class _IntegrationsSessionView(Protocol):
    """Session view exposing configured integrations."""

    @property
    def configured_integrations(self) -> Iterable[str]:
        """Names of configured integration instances."""

    @property
    def configured_integrations_known(self) -> bool:
        """True when the configured integrations set is authoritative."""


class IntegrationsView(Protocol):
    """View over resolved session integrations for tool availability."""

    @property
    def session(self) -> _IntegrationsSessionView:
        """Session instance exposing configured integrations."""


def _sources_for_view(
    view: IntegrationsView,
    resolved_integrations: dict[str, Any] | None,
) -> dict[str, dict[str, Any]]:
    raw_sources = availability_view(resolved_integrations or {})
    sources = dict(raw_sources)
    sources[_ACTION_SESSION_SOURCE] = {
        "session": view.session,
        "configured_integrations": tuple(view.session.configured_integrations),
        "configured_integrations_known": view.session.configured_integrations_known,
        "available_capabilities": getattr(view.session, "available_capabilities", {}),
    }
    return sources


def get_action_tools_from_integrations_view(
    view: IntegrationsView,
    *,
    resolved_integrations: dict[str, Any] | None = None,
) -> list[RegisteredTool]:
    """Return action and chat tools available to the single turn agent.

    A tool whose availability check raises is reported and left out, so one
    broken integration never fails the turn. Tools bridged from configured MCP
    servers are appended after the registry's.
    """
    sources = _sources_for_view(view, resolved_integrations)
    tools: list[RegisteredTool] = []
    for candidate in _registered_single_turn_tools().values():
        try:
            if not candidate.is_available(sources):
                continue
        except Exception as exc:
            _report_failed_check(candidate.name, exc)
            continue
        tools.append(candidate)
    names = {tool.name for tool in tools}
    tools.extend(
        tool
        for tool in resolve_dynamic_tools(resolved_integrations or {})
        if tool.name not in names
    )
    return tools


def _report_failed_check(tool_name: str, exc: Exception) -> None:
    """Report a tool whose availability check raised, once per process."""
    if tool_name in _reported_checks:
        return
    _reported_checks.add(tool_name)
    report_exception(
        exc,
        logger=logger,
        message=f"{tool_name} left out of the turn: its availability check failed",
        severity="warning",
        tags={"surface": "tool", "tool_name": tool_name},
        include_traceback=False,
    )


def _registered_single_turn_tools() -> dict[str, RegisteredTool]:
    return {
        candidate.name: candidate
        for surface in _SINGLE_TURN_TOOL_SURFACES
        for candidate in resolve_surface_tools(surface)
    }


def registered_single_turn_tool_names() -> frozenset[str]:
    """Return every registered tool name the single-turn agent can reach."""
    return frozenset(_registered_single_turn_tools())


def get_action_tool(name: str) -> RegisteredTool | None:
    """Return a registered action tool by name."""
    return resolve_surface_tool_map(ToolSurface.ACTION).get(name)


def action_tool_names(tools: Iterable[RegisteredTool]) -> tuple[str, ...]:
    return tuple(tool.name for tool in tools)


__all__ = [
    "IntegrationsView",
    "action_tool_names",
    "get_action_tool",
    "get_action_tools_from_integrations_view",
    "registered_single_turn_tool_names",
]
