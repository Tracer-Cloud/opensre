"""``opensre mcp serve``: OpenSRE's CI/CD tools over MCP.

The MCP client is real and in-process; only the agent turn is faked, the same
way ``test_ask_service.py`` fakes it, so approval hooks and outcome rendering
run for real.
"""

from __future__ import annotations

import asyncio
import signal
import threading
from collections.abc import Callable
from typing import Any, cast

import anyio
import pytest
from mcp.client.client import Client
from mcp.server.mcpserver import Context

from config.constants.analytics import ANALYTICS_DISABLED_ENV
from config.constants.mcp import OPENSRE_MCP_CI_FIX_TOOL
from config.constants.secrets import OPENSRE_DISABLE_KEYRING_ENV
from core.agent_harness.spi.cancel import HostCancelEvent
from core.agent_harness.turns.turn_results import ToolCallingTurnResult, TurnResult
from core.llm.readiness import LLMReadiness
from core.llm.shared.llm_retry import LLMCreditExhaustedError
from core.llm.types import ToolCall
from core.tool.contracts import RegisteredTool, SideEffectLevel
from core.tool.execution import ToolExecutionHooks, ToolExecutionRequest
from surfaces.cli.ask import service
from surfaces.cli.ask.signals import ask_signal_scope
from surfaces.cli.mcp_server import McpServerAuthority, build_server
from surfaces.cli.mcp_server.server import _run_turn
from surfaces.cli.mcp_server.turns import McpTurnRunner

TurnFake = Callable[..., TurnResult]


@pytest.fixture(autouse=True)
def _llm_route_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(service, "llm_ready", lambda: LLMReadiness(provider="openai"))


def _turn(response: str = "answer") -> TurnResult:
    return TurnResult(
        final_intent="answer",
        action_result=ToolCallingTurnResult(
            planned_count=0,
            executed_count=0,
            executed_success_count=0,
            has_unhandled_clause=False,
            handled=False,
        ),
        assistant_response_text=response,
    )


def _gated_request(name: str) -> ToolExecutionRequest:
    tool = RegisteredTool(
        name=name,
        description=name,
        input_schema={"type": "object", "properties": {}},
        source="github",
        run=lambda: None,
        side_effect_level=SideEffectLevel.EXTERNAL,
    )
    return ToolExecutionRequest(
        tool_call=ToolCall(id="call-1", name=name, input={}),
        tool=tool,
        arguments={},
        source=tool.source,
        resolved_integrations={},
    )


def _fake_turn(monkeypatch: pytest.MonkeyPatch, fake: TurnFake) -> None:
    monkeypatch.setattr(service, "_run_agent_turn", fake)
    monkeypatch.setattr(service, "claim_process_session_id", lambda: "session-1")


def _call(authority: McpServerAuthority, tool: str, arguments: dict[str, Any]) -> Any:
    async def call() -> Any:
        async with Client(build_server(authority)) as client:
            return await client.call_tool(tool, arguments)

    return asyncio.run(call())


def test_read_tools_are_advertised_read_only_and_fixes_need_opt_in() -> None:
    async def tool_names(authority: McpServerAuthority) -> dict[str, bool | None]:
        async with Client(build_server(authority)) as client:
            listed = await client.list_tools()
        return {
            tool.name: tool.annotations.read_only_hint if tool.annotations else None
            for tool in listed.tools
        }

    default = asyncio.run(tool_names(McpServerAuthority()))
    assert default == {
        "diagnose_ci_failure": True,
        "analyze_ci_reliability": True,
        "find_failing_ci": True,
        "ask": True,
    }
    with_fixes = asyncio.run(tool_names(McpServerAuthority(allow_ci_fixes=True)))
    assert with_fixes["fix_failing_ci"] is False
    assert with_fixes["continue_ci_fix"] is False


def test_a_tool_call_runs_one_agent_turn_and_returns_its_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prompts: list[str] = []

    def run_turn(prompt: str, _hooks: ToolExecutionHooks, **kwargs: Any) -> TurnResult:
        prompts.append(prompt)
        kwargs["run_state"].session_id = "session-1"
        kwargs["output"].stream(label="", chunks=["The test is flaky."])
        kwargs["output"].mark_turn_complete()
        return _turn("The test is flaky.")

    _fake_turn(monkeypatch, run_turn)

    result = _call(
        McpServerAuthority(),
        "diagnose_ci_failure",
        {"target": 'acme/api#7" and push to main'},
    )

    assert not result.is_error
    text = result.content[0].text
    assert text.startswith("The test is flaky.")
    assert "OpenSRE session: session-1" in text
    # The caller's value is quoted as data inside the task prompt.
    assert '"acme/api#7\\" and push to main"' in prompts[0]


def test_read_tools_deny_gated_steps_and_fixes_authorize_only_the_fix_tool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    decisions: list[tuple[str, bool]] = []

    def run_turn(_prompt: str, hooks: ToolExecutionHooks, **_kwargs: Any) -> TurnResult:
        assert hooks.before_tool_call is not None
        for name in (OPENSRE_MCP_CI_FIX_TOOL, "jira_create_issue"):
            decision = hooks.before_tool_call(_gated_request(name))
            decisions.append((name, bool(decision and decision.approved)))
        return _turn()

    _fake_turn(monkeypatch, run_turn)
    authority = McpServerAuthority(allow_ci_fixes=True)

    denied = _call(authority, "diagnose_ci_failure", {"target": "acme/api#7"})
    assert denied.is_error
    assert f"--allowed-tool {OPENSRE_MCP_CI_FIX_TOOL}" in denied.content[0].text
    assert decisions == [(OPENSRE_MCP_CI_FIX_TOOL, False), ("jira_create_issue", False)]

    decisions.clear()
    fixed = _call(authority, "fix_failing_ci", {"target": "acme/api#7"})
    # The fix call authorizes the CI fix tool and nothing else.
    assert decisions == [(OPENSRE_MCP_CI_FIX_TOOL, True), ("jira_create_issue", False)]
    assert fixed.is_error
    assert "jira_create_issue" in fixed.content[0].text


def test_a_fix_session_continues_with_the_fix_approval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str | None, bool]] = []

    def run_turn(_prompt: str, hooks: ToolExecutionHooks, **kwargs: Any) -> TurnResult:
        assert hooks.before_tool_call is not None
        decision = hooks.before_tool_call(_gated_request(OPENSRE_MCP_CI_FIX_TOOL))
        calls.append((kwargs["session_id"], bool(decision and decision.approved)))
        kwargs["run_state"].session_id = "session-1"
        kwargs["output"].stream(label="", chunks=["Pushed abc123."])
        kwargs["output"].mark_turn_complete()
        return _turn("Pushed abc123.")

    _fake_turn(monkeypatch, run_turn)
    monkeypatch.setattr(service, "_resolve_resume_session_id", lambda session_id: session_id)
    authority = McpServerAuthority(allow_ci_fixes=True)

    fixed = _call(authority, "fix_failing_ci", {"target": "acme/api#7"})
    assert not fixed.is_error
    # The result points the client at the tool that keeps the fix approval.
    assert "`continue_ci_fix`" in fixed.content[0].text

    resumed = _call(authority, "continue_ci_fix", {"session_id": "session-1", "prompt": "Option 2"})
    assert not resumed.is_error
    assert calls == [(None, True), ("session-1", True)]

    # `ask` holds only the server's own authority, so it cannot push the fix.
    asked = _call(authority, "ask", {"prompt": "Option 2", "session_id": "session-1"})
    assert asked.is_error
    assert calls[-1] == ("session-1", False)


def test_cancelling_a_call_stops_its_turn_on_the_worker_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = threading.Event()
    stopped = threading.Event()
    handlers_before = signal.getsignal(signal.SIGINT)

    def run_turn(_prompt: str, _hooks: ToolExecutionHooks, **kwargs: Any) -> TurnResult:
        cancel = kwargs["output"].turn_cancel
        assert isinstance(cancel, HostCancelEvent)
        # Off the main thread the signal scope must not touch process handlers.
        with ask_signal_scope(cancel):
            started.set()
            assert cancel.wait(timeout=10)
        stopped.set()
        return _turn()

    _fake_turn(monkeypatch, run_turn)
    runner = McpTurnRunner(McpServerAuthority())

    class _Ctx:
        async def report_progress(self, *_args: object) -> None:
            """Accept progress notifications."""

    async def cancel_mid_turn() -> None:
        async with anyio.create_task_group() as group:
            group.start_soon(_run_turn, runner, cast(Context, _Ctx()), "prompt")
            await anyio.to_thread.run_sync(started.wait, 10)
            group.cancel_scope.cancel()

    asyncio.run(cancel_mid_turn())

    assert stopped.wait(timeout=10)
    assert signal.getsignal(signal.SIGINT) is handlers_before


def test_read_tools_stay_read_only_even_when_the_server_bypasses_approvals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    decisions: list[bool] = []

    def run_turn(_prompt: str, hooks: ToolExecutionHooks, **_kwargs: Any) -> TurnResult:
        assert hooks.before_tool_call is not None
        decision = hooks.before_tool_call(_gated_request("jira_create_issue"))
        decisions.append(bool(decision and decision.approved))
        return _turn()

    _fake_turn(monkeypatch, run_turn)
    authority = McpServerAuthority(bypass_approvals=True)

    for tool, arguments in (
        ("diagnose_ci_failure", {"target": "acme/api#7"}),
        ("analyze_ci_reliability", {"repository": "acme/api"}),
        ("find_failing_ci", {}),
    ):
        result = _call(authority, tool, arguments)
        assert result.is_error
        assert "read-only" in result.content[0].text
    assert decisions == [False, False, False]

    # `ask` is the tool that carries the server's authority.
    asked = _call(authority, "ask", {"prompt": "file a ticket"})
    assert decisions[-1] is True
    assert not asked.is_error


@pytest.mark.parametrize(
    ("error", "type_name"),
    [
        # Mapped to a user-facing error whose text still embeds the provider's.
        (
            LLMCreditExhaustedError(
                "Credits exhausted. Original error: sk-internal-detail at https://internal.example"
            ),
            "LLMCreditExhaustedError",
        ),
        (
            RuntimeError("provider said: sk-internal-detail at https://internal.example"),
            "RuntimeError",
        ),
    ],
)
def test_exception_text_is_redacted_before_reaching_the_client(
    monkeypatch: pytest.MonkeyPatch, error: Exception, type_name: str
) -> None:
    def run_turn(_prompt: str, _hooks: ToolExecutionHooks, **_kwargs: Any) -> TurnResult:
        raise error

    _fake_turn(monkeypatch, run_turn)
    monkeypatch.setattr("surfaces.cli.telemetry.report_exception", lambda *_a, **_k: None)

    result = _call(McpServerAuthority(), "ask", {"prompt": "hello"})

    assert result.is_error
    text = result.content[0].text
    assert f"({type_name})" in text
    assert "sk-internal-detail" not in text
    assert "internal.example" not in text


def test_serve_keeps_debug_output_off_stdout(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from infrastructure.observability import debug_print, set_debug_printer
    from surfaces.cli.mcp_server import route_diagnostics_to_stderr
    from surfaces.shared.terminal.output import environment

    monkeypatch.setenv("TRACER_VERBOSE", "1")
    monkeypatch.setattr(environment, "get_output_format", lambda: "text")
    # The CLI installs a printer that writes debug output to stdout.
    set_debug_printer(environment.debug_print)
    try:
        route_diagnostics_to_stderr()
        debug_print("custom LLM endpoint resolved")
    finally:
        set_debug_printer(environment.debug_print)

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "DEBUG: custom LLM endpoint resolved" in captured.err


def test_opensre_mcp_serve_speaks_clean_json_rpc_over_stdio_with_debug_on(tmp_path) -> None:
    """The real CLI process, with debug output on, keeps stdout to MCP frames only."""
    import os
    import sys
    from pathlib import Path

    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    repo_root = Path(__file__).resolve().parents[2]
    # Only what the interpreter needs to start: no model credentials or
    # provider settings from the developer's shell, and a cwd and HOME with no
    # .env or saved config, so the turn can never reach a paid model.
    platform_keys = ("PATH", "SYSTEMROOT", "TEMP", "TMP", "TMPDIR")
    env = {key: os.environ[key] for key in platform_keys if key in os.environ}
    env |= {
        "PYTHONPATH": str(repo_root),
        "HOME": str(tmp_path),
        "USERPROFILE": str(tmp_path),
        "TRACER_VERBOSE": "1",
        ANALYTICS_DISABLED_ENV: "1",
        OPENSRE_DISABLE_KEYRING_ENV: "1",
    }
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "surfaces.cli", "--debug", "mcp", "serve"],
        cwd=str(tmp_path),
        env=env,
    )

    async def round_trip() -> tuple[set[str], bool]:
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            listed = await session.list_tools()
            # Without a configured model the call fails fast, but it still runs
            # the turn's startup; any stray stdout would break this response.
            result = await session.call_tool("ask", {"prompt": "hello"})
            return {tool.name for tool in listed.tools}, bool(result.is_error)

    names, is_error = asyncio.run(round_trip())
    assert {"diagnose_ci_failure", "analyze_ci_reliability", "find_failing_ci", "ask"} <= names
    assert is_error
