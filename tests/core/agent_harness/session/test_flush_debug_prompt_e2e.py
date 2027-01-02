"""End-to-end persistence tests for debug system prompts and session flush/resume."""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any

import pytest
from rich.console import Console

from config.constants.conversation_history import OPENSRE_LLM_COMPACTION_ENV
from config.constants.prompt_log import PROMPT_LOG_DISABLED_ENV
from core.agent_harness import SessionManager
from core.agent_harness.ports import TurnBinding
from core.agent_harness.session import InMemorySessionStore, JsonlSessionRepo, JsonlSessionStore
from core.agent_harness.session.persistence.contracts import RestoreContextKey
from core.agent_harness.session.persistence.paths import session_path
from core.agent_harness.turns.headless_adapters import (
    BufferOutputSink,
    EmptyPromptContextProvider,
    NullToolProvider,
)
from core.agent_harness.turns.headless_build import InMemoryHeadlessBuild
from core.llm.types import AgentLLMResponse
from core.state.transcript_window import SESSION_SUMMARY_PREFIX
from infrastructure.process.boot import CLI_PROFILE
from surfaces.interactive_shell.command_registry import dispatch_slash
from surfaces.interactive_shell.runtime.core.state import ReplState
from surfaces.interactive_shell.runtime.session_shutdown import close_repl_session
from surfaces.interactive_shell.runtime.shell_turn_execution import execute_shell_turn
from surfaces.interactive_shell.session import Session
from surfaces.shared.process_boot import configure_process
from tests.core.agent.orchestration.action_execution_test_harness import FakeActionLLM
from tests.shared.session_file import assert_session_file_integrity


def _capture() -> tuple[Console, io.StringIO]:
    buf = io.StringIO()
    return Console(file=buf, force_terminal=False, highlight=False, width=120), buf


def _persisted_chat_pairs(records: list[dict[str, Any]]) -> list[tuple[Any, Any]]:
    return [
        (rec.get("role"), rec.get("content"))
        for rec in records
        if rec.get("type") == "message"
        and not (
            isinstance(rec.get("metadata"), dict)
            and rec["metadata"].get("debug") == "system_prompt"
        )
    ]


def _debug_system_prompts(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        rec
        for rec in records
        if rec.get("type") == "message"
        and isinstance(rec.get("metadata"), dict)
        and rec["metadata"].get("debug") == "system_prompt"
    ]


def test_e2e_shell_turn_runner_flush_compact_and_resume_with_prompt_log_disabled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real multi-turn TurnRunner + /compact + close + /resume preserves chat despite debug prompts."""
    from config.constants import paths as paths_constants

    monkeypatch.setenv("OPENSRE_HOME", str(tmp_path))
    monkeypatch.setattr(paths_constants, "OPENSRE_HOME_DIR", tmp_path, raising=False)
    monkeypatch.setenv(PROMPT_LOG_DISABLED_ENV, "1")
    monkeypatch.setenv(OPENSRE_LLM_COMPACTION_ENV, "0")
    configure_process(CLI_PROFILE)

    fake_llm = FakeActionLLM(
        [
            AgentLLMResponse(content="Checkout latency spiked in eu-west-1."),
            AgentLLMResponse(content="Error rate on checkout-api is 4.2%."),
            AgentLLMResponse(content="Root cause is the redis pool saturation."),
        ]
    )
    monkeypatch.setattr("core.llm.factory.get_llm", lambda *_args, **_kwargs: fake_llm)

    store = JsonlSessionStore()
    session = Session(store=store)
    session.long_term_memory_enabled = False
    session.resolved_integrations_cache = {}
    SessionManager(store=store, repo=JsonlSessionRepo()).open_store(session)
    session_id = session.session_id
    console, _buf = _capture()

    turn1 = execute_shell_turn("Check checkout latency", session, console, is_tty=False)
    assert turn1.answered
    assert turn1.primary_response_text == "Checkout latency spiked in eu-west-1."

    path = session_path(session_id)
    records_after_turn1 = assert_session_file_integrity(path, expected_markers={"message", "leaf"})
    assert len(_debug_system_prompts(records_after_turn1)) == 1
    assert _persisted_chat_pairs(records_after_turn1) == [
        ("user", "Check checkout latency"),
        ("assistant", "Checkout latency spiked in eu-west-1."),
    ]

    turn2 = execute_shell_turn("Check error rate too", session, console, is_tty=False)
    assert turn2.answered
    assert turn2.primary_response_text == "Error rate on checkout-api is 4.2%."

    loaded_after_turn2 = JsonlSessionRepo().load_session(session_id)
    assert loaded_after_turn2 is not None
    assert loaded_after_turn2[RestoreContextKey.CLI_AGENT_MESSAGES] == [
        ("user", "Check checkout latency"),
        ("assistant", "Checkout latency spiked in eu-west-1."),
        ("user", "Check error rate too"),
        ("assistant", "Error rate on checkout-api is 4.2%."),
    ]

    assert dispatch_slash("/compact", session, console) is True
    turn3 = execute_shell_turn("Summarize findings", session, console, is_tty=False)
    assert turn3.answered
    assert turn3.primary_response_text == "Root cause is the redis pool saturation."

    expected_live = list(session.agent.messages)
    assert expected_live[0][1].startswith(SESSION_SUMMARY_PREFIX)
    assert expected_live[1:] == [
        ("user", "Check error rate too"),
        ("assistant", "Error rate on checkout-api is 4.2%."),
        ("user", "Summarize findings"),
        ("assistant", "Root cause is the redis pool saturation."),
    ]

    close_repl_session(session, ReplState())

    final_records = assert_session_file_integrity(
        path, expected_markers={"message", "compaction", "leaf"}
    )
    assert len(_debug_system_prompts(final_records)) == 3

    resumed_session = Session(store=store)
    resumed_session.long_term_memory_enabled = False
    store.open_session(resumed_session)
    resume_console, resume_buf = _capture()
    assert dispatch_slash(f"/resume {session_id[:8]}", resumed_session, resume_console) is True
    assert resumed_session.session_id == session_id
    assert resumed_session.agent.messages == expected_live
    assert "Root cause is the redis pool saturation." in resume_buf.getvalue()
    assert (
        sum(1 for _role, text in resumed_session.agent.messages if text == "Check error rate too")
        == 1
    )


def test_e2e_shell_goal_run_spanning_full_window_between_flushes_survives_resume(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A /goal run >11 exchanges after a prior flush must survive flush and /resume."""
    from config.constants import paths as paths_constants
    from config.constants.conversation_history import OPENSRE_STRUCTURED_HISTORY_ENV
    from core.agent_harness.session_goal.goal import (
        SessionGoal,
        SessionGoalStatus,
        attach_session_goal,
    )

    monkeypatch.setenv("OPENSRE_HOME", str(tmp_path))
    monkeypatch.setattr(paths_constants, "OPENSRE_HOME_DIR", tmp_path, raising=False)
    monkeypatch.setenv(PROMPT_LOG_DISABLED_ENV, "1")
    monkeypatch.setenv(OPENSRE_STRUCTURED_HISTORY_ENV, "0")
    configure_process(CLI_PROFILE)

    responses = [
        AgentLLMResponse(content="Baseline check complete."),
        *[AgentLLMResponse(content=f"Goal step {idx} complete.") for idx in range(1, 15)],
        AgentLLMResponse(content="Post-resume check complete."),
    ]
    fake_llm = FakeActionLLM(responses)
    monkeypatch.setattr("core.llm.factory.get_llm", lambda *_args, **_kwargs: fake_llm)

    def _evaluate_goal(goal: SessionGoal, _result: Any, *, session: Any = None) -> str:
        updated = goal.with_completed(frozenset(range(goal.turns_used)))
        if session is not None:
            attach_session_goal(session, updated)
        if updated.turns_used >= 14:
            return SessionGoalStatus.ACHIEVED
        return SessionGoalStatus.ACTIVE

    monkeypatch.setattr(
        "core.agent_harness.turns.headless_agent.build_session_goal_evaluator",
        lambda *_args, **_kwargs: _evaluate_goal,
    )

    store = JsonlSessionStore()
    session1 = Session(store=store)
    session1.long_term_memory_enabled = False
    session1.resolved_integrations_cache = {}
    SessionManager(store=store, repo=JsonlSessionRepo()).open_store(session1)
    session_id = session1.session_id
    console, _buf = _capture()

    turn0 = execute_shell_turn("Initial baseline check", session1, console, is_tty=False)
    assert turn0.answered
    assert turn0.primary_response_text == "Baseline check complete."
    close_repl_session(session1, ReplState())

    # Resume, then execute one multi-turn /goal run exceeding the 11-exchange retained window.
    session2 = Session(store=store)
    session2.long_term_memory_enabled = False
    store.open_session(session2)
    assert dispatch_slash(f"/resume {session_id[:8]}", session2, console) is True
    attach_session_goal(
        session2,
        SessionGoal(
            condition="Finish 14 investigation steps",
            max_outer_turns=14,
            checklist=tuple(f"step {idx}" for idx in range(1, 15)),
        ),
    )

    goal_turn = execute_shell_turn("Run full investigation", session2, console, is_tty=False)
    assert goal_turn.answered
    assert goal_turn.primary_response_text == "Goal step 14 complete."

    expected_goal_live = list(session2.agent.messages)
    assert expected_goal_live[0][1].startswith(SESSION_SUMMARY_PREFIX)
    assert "Initial baseline check" in expected_goal_live[0][1]
    assert expected_goal_live[-1] == ("assistant", "Goal step 14 complete.")
    assert len(expected_goal_live) == 23

    close_repl_session(session2, ReplState())

    records = assert_session_file_integrity(
        session_path(session_id),
        expected_markers={"message", "compaction", "leaf"},
    )
    assert len(_debug_system_prompts(records)) == 15

    session3 = Session(store=store)
    session3.long_term_memory_enabled = False
    store.open_session(session3)
    resume3_console, resume3_buf = _capture()
    assert dispatch_slash(f"/resume {session_id[:8]}", session3, resume3_console) is True
    assert session3.session_id == session_id
    assert session3.agent.messages == expected_goal_live
    assert "Goal step 14 complete." in resume3_buf.getvalue()

    followup = execute_shell_turn("Post-resume check", session3, console, is_tty=False)
    assert followup.answered
    assert followup.primary_response_text == "Post-resume check complete."
    expected_after_followup = list(session3.agent.messages)
    close_repl_session(session3, ReplState())

    session4 = Session(store=store)
    session4.long_term_memory_enabled = False
    store.open_session(session4)
    assert dispatch_slash(f"/resume {session_id[:8]}", session4, console) is True
    assert session4.agent.messages == expected_after_followup


def test_e2e_headless_in_memory_close_and_rotate_preserves_messages_with_debug_prompt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Headless InMemorySessionStore + SessionManager close and /new rotation preserve chat."""
    monkeypatch.setenv(PROMPT_LOG_DISABLED_ENV, "1")

    fake_llm = FakeActionLLM(
        [
            AgentLLMResponse(content="First response"),
            AgentLLMResponse(content="Second response"),
        ]
    )
    store = InMemorySessionStore()
    session = Session(store=store)
    session.long_term_memory_enabled = False
    session.resolved_integrations_cache = {}
    manager = SessionManager(store=store, repo=JsonlSessionRepo())
    manager.open_store(session)

    agent = InMemoryHeadlessBuild(session=session, output=BufferOutputSink()).agent(
        tools=NullToolProvider(),
        prompts=EmptyPromptContextProvider(),
        llm_factory=lambda: fake_llm,
    )
    result1 = agent.handle("First prompt", TurnBinding(session=session))
    assert result1.primary_response_text == "First response"

    saved_messages = list(session.agent.messages)
    saved_evidence = list(session.agent.turn_evidence)
    old_id = session.session_id

    manager.rotate_in_place(session)
    old_records = store.read(old_id)
    assert len(_debug_system_prompts(old_records)) == 1
    assert _persisted_chat_pairs(old_records) == [
        ("user", "First prompt"),
        ("assistant", "First response"),
    ]

    manager.carry_forward(session, messages=saved_messages, evidence=saved_evidence)
    result2 = agent.handle("Second prompt", TurnBinding(session=session))
    assert result2.primary_response_text == "Second response"

    new_id = session.session_id
    manager.close(session, extract_memory=False)
    new_records = store.read(new_id)
    assert len(_debug_system_prompts(new_records)) == 1
    assert _persisted_chat_pairs(new_records) == [
        ("user", "First prompt"),
        ("assistant", "First response"),
        ("user", "Second prompt"),
        ("assistant", "Second response"),
    ]
