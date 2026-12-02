"""Run one OpenSRE agent turn for an MCP tool call.

An MCP tool call is a headless ``opensre ask`` turn: the same agent, the same
fail-closed approval policy, and the same normalized :class:`AskOutcome`. The
server's own authority (``--allowed-tool`` / ``--dangerously-bypass-approvals``)
applies to every call; a tool may add the one approval its task needs.

Turns run on a worker thread so the MCP event loop keeps serving pings and
cancellations. They run one at a time: a coding agent that fires several calls
at once queues them rather than racing shared session and checkout state.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass

from core.agent_harness.ports import ToolEventObserver
from core.agent_harness.spi.cancel import HostCancelEvent
from surfaces.cli.ask.service import AskOutcome, AskStatus, run_ask


@dataclass(frozen=True, slots=True)
class McpServerAuthority:
    """Approval authority the operator granted when starting the server."""

    allowed_tools: tuple[str, ...] = ()
    bypass_approvals: bool = False
    allow_ci_fixes: bool = False


class McpTurnRunner:
    """Serialize agent turns and apply the server's approval authority."""

    def __init__(self, authority: McpServerAuthority) -> None:
        self._authority = authority
        self._lock = threading.Lock()

    @property
    def authority(self) -> McpServerAuthority:
        """The authority every turn this runner starts is held to."""
        return self._authority

    def run(
        self,
        prompt: str,
        *,
        session_id: str | None = None,
        extra_allowed_tools: tuple[str, ...] = (),
        tool_event_observer: ToolEventObserver | None = None,
        cancel_event: HostCancelEvent | None = None,
        read_only: bool = False,
    ) -> AskOutcome:
        """Run one turn, waiting for any earlier turn to finish first.

        A ``read_only`` turn gets no approval authority at all, whatever the
        server was started with, so a tool advertised as read-only cannot run
        a gated step.
        """
        bypass = self._authority.bypass_approvals and not read_only
        allowed: tuple[str, ...] = ()
        if not read_only and not bypass:
            allowed = tuple(dict.fromkeys((*self._authority.allowed_tools, *extra_allowed_tools)))
        with self._lock:
            if cancel_event is not None and cancel_event.is_set():
                return AskOutcome(
                    status=AskStatus.CANCELLED, response="Cancelled before it started."
                )
            return run_ask(
                prompt,
                allowed_tools=allowed,
                bypass_approvals=bypass,
                tool_event_observer=tool_event_observer,
                resume_session_id=session_id,
                ephemeral=False,
                cancel_event=cancel_event,
            )


__all__ = ["McpServerAuthority", "McpTurnRunner"]
