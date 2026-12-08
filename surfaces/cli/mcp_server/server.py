"""OpenSRE as an MCP server: CI/CD reliability tools for coding agents.

Every tool runs one headless OpenSRE agent turn (see :mod:`.turns`) and returns
the agent's answer as text. The read tools carry ``readOnlyHint`` and run with
no approval authority, whatever the server was started with, so a gated step
ends the call with an error that names it. ``ask`` gets the server's authority;
``fix_failing_ci`` and ``continue_ci_fix`` exist only with ``--allow-ci-fixes``.
"""

from __future__ import annotations

import asyncio
import logging
from functools import partial
from typing import Annotated, Any

import anyio
import anyio.to_thread
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

import surfaces.cli.mcp_server.prompts as prompts
from config.constants.mcp import (
    OPENSRE_MCP_CI_DAYS_DEFAULT,
    OPENSRE_MCP_CI_DAYS_MAX,
    OPENSRE_MCP_CI_FIX_TOOL,
    OPENSRE_MCP_SERVER_NAME,
)
from core.agent_harness.ports import ToolEventObserver
from core.agent_harness.spi.cancel import HostCancelEvent
from surfaces.cli.ask.progress import status_for_tool_event
from surfaces.cli.ask.service import AskOutcome, AskStatus
from surfaces.cli.mcp_server.turns import McpServerAuthority, McpTurnRunner

logger = logging.getLogger(__name__)

_INSTRUCTIONS = (
    "OpenSRE is a CI/CD reliability agent. Use it when CI is red: to explain why a "
    "workflow run or pull request failed, to measure a repository's CI reliability, "
    "to find every failing pull request, or (when enabled) to push a fix. Each call "
    "runs a full investigation and can take minutes. Results end with an OpenSRE "
    "session id; pass it as session_id to the follow-up tool the result names, to "
    "follow up or answer a question."
)

_ASK = "ask"
_CONTINUE_CI_FIX = "continue_ci_fix"

_READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=True)
_MAY_ACT = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=True)

Target = Annotated[
    str,
    Field(
        min_length=1,
        description=(
            "A GitHub Actions run URL, a pull request (URL or owner/repo#number), "
            "or a branch (owner/repo@branch)."
        ),
    ),
]
SessionId = Annotated[
    str | None,
    Field(
        description="An OpenSRE session id from an earlier result, to continue that session.",
    ),
]


def _progress_observer(ctx: Context) -> ToolEventObserver:
    """Forward the agent's tool activity to the client as progress notifications.

    The agent reports from its own worker threads, so notifications are
    scheduled on the server's loop without waiting; a failed notification never
    affects the turn.
    """
    loop = asyncio.get_running_loop()
    step = 0

    def observe(kind: str, data: dict[str, Any]) -> None:
        nonlocal step
        message = status_for_tool_event(kind, data)
        if message is None or loop.is_closed():
            return
        step += 1
        try:
            asyncio.run_coroutine_threadsafe(ctx.report_progress(step, None, message), loop)
        except RuntimeError:
            logger.debug("[mcp-server] progress notification dropped", exc_info=True)

    return observe


def render_outcome(
    outcome: AskOutcome,
    *,
    authority: McpServerAuthority,
    read_only: bool = False,
    follow_up_tool: str = _ASK,
) -> str:
    """Return the tool result text, or raise ``ToolError`` for a failed turn.

    ``follow_up_tool`` is the tool that continues this session with the same
    approvals. Text built from an exception never reaches the client: it stays
    in the server log, and the client gets the exception type name only.
    """
    if outcome.status is AskStatus.SUCCESS:
        text = outcome.response
        if outcome.session_id:
            text += (
                f"\n\n---\nOpenSRE session: {outcome.session_id} "
                f"(pass as session_id to `{follow_up_tool}` to follow up)"
            )
        return text
    if outcome.status is AskStatus.NEEDS_INPUT:
        return (
            f"OpenSRE needs an answer before it can continue:\n\n{outcome.response}\n\n---\n"
            f"Reply by calling `{follow_up_tool}` with session_id={outcome.session_id} and "
            "the answer as prompt (an option number, or your own text)."
        )
    if outcome.status is AskStatus.APPROVAL_DENIED:
        tools = ", ".join(outcome.denied_tools)
        flags = " ".join(f"--allowed-tool {tool}" for tool in outcome.denied_tools)
        if read_only:
            raise ToolError(
                f"This tool is read-only, so OpenSRE stopped before running: {tools}. "
                "Use fix_failing_ci to push CI fixes, or `ask` on a server started "
                f"with `opensre mcp serve {flags}`."
            )
        hint = (
            f"The OpenSRE MCP server is not authorized to run: {tools}. "
            f"To allow it, restart the server with `opensre mcp serve {flags}`."
        )
        if OPENSRE_MCP_CI_FIX_TOOL in outcome.denied_tools and not authority.allow_ci_fixes:
            hint += " To let it push CI fixes, use --allow-ci-fixes and the fix_failing_ci tool."
        raise ToolError(hint)
    if outcome.status is AskStatus.CANCELLED:
        raise ToolError(outcome.response or "The OpenSRE run was cancelled.")
    if outcome.error and outcome.error.exception_type:
        logger.error(
            "[mcp-server] OpenSRE run failed (%s): %s%s",
            outcome.error.exception_type,
            outcome.error.message,
            f" Suggestion: {outcome.error.suggestion}" if outcome.error.suggestion else "",
        )
        raise ToolError(
            f"OpenSRE did not complete the request ({outcome.error.exception_type}). "
            "Details are in the OpenSRE MCP server's log (its stderr)."
        )
    message = outcome.error.message if outcome.error else "The OpenSRE run did not complete."
    if outcome.error and outcome.error.suggestion:
        message += f"\nSuggestion: {outcome.error.suggestion}"
    raise ToolError(message)


async def _run_turn(
    runner: McpTurnRunner,
    ctx: Context,
    prompt: str,
    *,
    session_id: str | None = None,
    extra_allowed_tools: tuple[str, ...] = (),
    read_only: bool = False,
    follow_up_tool: str = _ASK,
) -> str:
    cancel_event = HostCancelEvent()
    run = partial(
        runner.run,
        prompt,
        session_id=session_id,
        extra_allowed_tools=extra_allowed_tools,
        tool_event_observer=_progress_observer(ctx),
        cancel_event=cancel_event,
        read_only=read_only,
    )
    try:
        # Abandoning lets a client cancellation return at once; the event then
        # stops the still-running turn at its next checkpoint.
        outcome = await anyio.to_thread.run_sync(run, abandon_on_cancel=True)
    except anyio.get_cancelled_exc_class():
        cancel_event.set()
        raise
    return render_outcome(
        outcome,
        authority=runner.authority,
        read_only=read_only,
        follow_up_tool=follow_up_tool,
    )


def build_server(authority: McpServerAuthority) -> MCPServer:
    """Build the OpenSRE MCP server for one ``opensre mcp serve`` process."""
    runner = McpTurnRunner(authority)
    server: MCPServer = MCPServer(name=OPENSRE_MCP_SERVER_NAME, instructions=_INSTRUCTIONS)

    async def diagnose_ci_failure(target: Target, ctx: Context) -> str:
        """Explain why CI failed for a workflow run, pull request, or branch.

        Reads the failing jobs' logs, separates code-caused from CI-caused
        failures (flaky tests, infrastructure, configuration), cites the log
        lines, and proposes a concrete fix. Read only.
        """
        return await _run_turn(
            runner, ctx, prompts.diagnose_ci_failure_prompt(target), read_only=True
        )

    async def analyze_ci_reliability(
        repository: Annotated[
            str, Field(min_length=1, description="GitHub repository as owner/repo.")
        ],
        ctx: Context,
        days: Annotated[
            int,
            Field(
                ge=1,
                le=OPENSRE_MCP_CI_DAYS_MAX,
                description="How many days of CI history to analyze.",
            ),
        ] = OPENSRE_MCP_CI_DAYS_DEFAULT,
    ) -> str:
        """Measure a repository's CI reliability over a window of days.

        Reports failure rate, CI-caused versus code-caused failures, developer
        hours lost, and time the default branch stayed red, with the changes
        that would help most. Read only.
        """
        return await _run_turn(
            runner,
            ctx,
            prompts.analyze_ci_reliability_prompt(repository, days),
            read_only=True,
        )

    async def find_failing_ci(
        ctx: Context,
        owner: Annotated[
            str | None,
            Field(
                description=(
                    "A GitHub owner or owner/repo to scan. Omit to scan everything "
                    "the connected GitHub account can see."
                ),
            ),
        ] = None,
    ) -> str:
        """List pull requests and branches whose CI is currently failing. Read only."""
        return await _run_turn(runner, ctx, prompts.find_failing_ci_prompt(owner), read_only=True)

    async def ask(
        prompt: Annotated[str, Field(min_length=1, description="The request, in plain language.")],
        ctx: Context,
        session_id: SessionId = None,
    ) -> str:
        """Ask OpenSRE anything about CI/CD or an incident, or answer its question.

        Runs with only the approvals the server was started with. Pass the
        session_id from an earlier result to continue that conversation.
        """
        return await _run_turn(runner, ctx, prompt, session_id=session_id)

    server.add_tool(
        diagnose_ci_failure,
        title="Diagnose a CI failure",
        annotations=_READ_ONLY,
        structured_output=False,
    )
    server.add_tool(
        analyze_ci_reliability,
        title="Analyze CI reliability",
        annotations=_READ_ONLY,
        structured_output=False,
    )
    server.add_tool(
        find_failing_ci,
        title="Find failing CI",
        annotations=_READ_ONLY,
        structured_output=False,
    )
    server.add_tool(
        ask,
        title="Ask OpenSRE",
        annotations=_READ_ONLY
        if not (authority.allowed_tools or authority.bypass_approvals)
        else _MAY_ACT,
        structured_output=False,
    )

    if authority.allow_ci_fixes:

        async def fix_failing_ci(
            target: Target,
            ctx: Context,
            instructions: Annotated[
                str | None,
                Field(description="Optional guidance for the fix."),
            ] = None,
        ) -> str:
            """Fix failing CI checks and push the fix for review.

            For a pull request, pushes to its branch; for a branch, pushes a new
            repair branch. Never force-pushes. Waits for the new checks and
            reports the commit and results. Continue the session, or answer
            its question, with continue_ci_fix.
            """
            return await _run_turn(
                runner,
                ctx,
                prompts.fix_failing_ci_prompt(target, instructions),
                extra_allowed_tools=(OPENSRE_MCP_CI_FIX_TOOL,),
                follow_up_tool=_CONTINUE_CI_FIX,
            )

        async def continue_ci_fix(
            session_id: Annotated[
                str,
                Field(min_length=1, description="The session id a fix_failing_ci result gave."),
            ],
            prompt: Annotated[
                str,
                Field(min_length=1, description="The answer to OpenSRE's question, or guidance."),
            ],
            ctx: Context,
        ) -> str:
            """Continue a fix_failing_ci session: answer its question or guide the fix.

            Runs with the same approval as fix_failing_ci, so the resumed
            session can still push the fix.
            """
            return await _run_turn(
                runner,
                ctx,
                prompt,
                session_id=session_id,
                extra_allowed_tools=(OPENSRE_MCP_CI_FIX_TOOL,),
                follow_up_tool=_CONTINUE_CI_FIX,
            )

        server.add_tool(
            fix_failing_ci,
            title="Fix failing CI",
            annotations=_MAY_ACT,
            structured_output=False,
        )
        server.add_tool(
            continue_ci_fix,
            title="Continue a CI fix",
            annotations=_MAY_ACT,
            structured_output=False,
        )
    return server


__all__ = ["build_server", "render_outcome"]
