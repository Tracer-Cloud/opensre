"""Characterization + cost tests for ``JsonlSessionStore.flush``.

``flush`` closes a session by appending a ``leaf`` record carrying the turn
counts. It reached those counts by re-parsing the whole session file after each
intervening append, so a long session paid three full ``read_text`` + per-line
``json.loads`` passes at the moment the user is waiting to exit.

The counts pinned here are the observable contract; the read count below is the
cost of producing them. The first test must pass before and after any change to
how the records are gathered.
"""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from core.agent_harness.session.persistence.contracts import RestoreContextKey
from core.agent_harness.session.persistence.jsonl_repo import JsonlSessionRepo
from core.agent_harness.session.persistence.jsonl_store import JsonlSessionStore
from core.agent_harness.session.persistence.paths import session_path


@pytest.fixture
def storage_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point session storage at a temp home so nothing touches ~/.opensre."""
    monkeypatch.setenv("OPENSRE_HOME", str(tmp_path))
    from config.constants import paths as paths_constants

    monkeypatch.setattr(paths_constants, "OPENSRE_HOME_DIR", tmp_path, raising=False)
    return tmp_path


def _session(session_id: str = "sess-flush", **overrides: Any) -> Any:
    """A minimal object satisfying ``SessionPersistenceSource``."""
    return SimpleNamespace(
        session_id=session_id,
        started_at=0.0,
        agent=SimpleNamespace(messages=overrides.pop("messages", [])),
        accumulated_context=overrides.pop("accumulated_context", {}),
    )


def _seed_turns(storage: JsonlSessionStore, session: Any) -> None:
    """Two chat turns and one alert turn, written the way the runtime writes them.

    ``append_turn`` puts ``kind`` at the record top level, which is where the
    counters read it — a stub built through ``append_custom_message`` would nest
    it under ``content`` and silently count zero.
    """
    storage.append_turn(session, "chat", "one")
    storage.append_turn(session, "chat", "two")
    storage.append_turn(session, "alert", "three")


def _leaf(session_id: str) -> dict[str, Any]:
    lines = session_path(session_id).read_text(encoding="utf-8").splitlines()
    leaves = [json.loads(line) for line in lines if json.loads(line).get("type") == "leaf"]
    assert len(leaves) == 1, f"expected exactly one leaf, got {len(leaves)}"
    return leaves[0]


def test_flush_leaf_counts_survive_context_and_message_appends(storage_home: Path) -> None:
    """The leaf's counts are the contract; the appends before it must not shift them.

    ``flush`` appends an accumulated-context record and the chat messages before
    counting. Neither is a ``turn_stub``, so both counts have to reflect the
    turns seeded here and nothing else.
    """
    # Arrange
    storage = JsonlSessionStore()
    session = _session(
        accumulated_context={"cluster": "prod"},
        messages=[("user", "hello"), ("assistant", "hi")],
    )
    storage.open_session(session)
    _seed_turns(storage, session)

    # Act
    storage.flush(session)

    # Assert
    leaf = _leaf(session.session_id)
    assert leaf["total_turns"] == 3
    assert leaf["chat_turns"] == 2


def test_flush_still_persists_context_and_messages(storage_home: Path) -> None:
    """Both appends must still reach the file, whatever flush does with records."""
    # Arrange
    storage = JsonlSessionStore()
    session = _session(
        accumulated_context={"cluster": "prod"},
        messages=[("user", "hello")],
    )
    storage.open_session(session)
    _seed_turns(storage, session)

    # Act
    storage.flush(session)

    # Assert
    records = [
        json.loads(line)
        for line in session_path(session.session_id).read_text(encoding="utf-8").splitlines()
    ]
    assert any(rec.get("custom_type") == "accumulated_context" for rec in records)
    assert any(rec.get("type") == "message" and rec["role"] == "user" for rec in records)


def test_goal_control_state_flush_does_not_finalize_the_active_turn(storage_home: Path) -> None:
    from core.agent_harness.session_goal.goal import SessionGoal
    from core.agent_harness.session_goal.persist import SESSION_GOAL_STATE_CUSTOM_TYPE

    storage = JsonlSessionStore()
    session = _session()
    session.session_goal = SessionGoal(condition="finish safely", max_outer_turns=3)
    session.offered_upgrade_ctas = set()
    session.pending_integration_setup_offer = None
    storage.open_session(session)
    storage.append_turn(session, "chat", "start")

    storage.flush_session_goal_control_state(session)
    session.session_goal = None
    storage.flush_session_goal_control_state(session)

    records = [
        json.loads(line)
        for line in session_path(session.session_id).read_text(encoding="utf-8").splitlines()
    ]
    goal_states = [
        record for record in records if record.get("custom_type") == SESSION_GOAL_STATE_CUSTOM_TYPE
    ]
    assert goal_states[-1]["content"]["session_goal"] is None
    assert not any(record.get("type") == "leaf" for record in records)


def test_goal_control_snapshot_keeps_goal_and_plan_consistent_after_a_write_failure(
    storage_home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from core.agent_harness.session_goal.goal import SessionGoal
    from core.agent_harness.task_plan.plan import PlanStep, PlanStepStatus, TaskPlan

    storage = JsonlSessionStore()
    session = _session()
    session.session_goal = SessionGoal(condition="finish safely", max_outer_turns=3)
    session.task_plan = TaskPlan(
        steps=(PlanStep(step="finish safely", status=PlanStepStatus.IN_PROGRESS),)
    )
    session.offered_upgrade_ctas = set()
    session.pending_integration_setup_offer = None
    storage.open_session(session)
    storage.append_turn(session, "chat", "start")
    storage.flush(session)
    session.session_goal = None
    session.task_plan = None

    def _fail_goal_state_write(*_args: object) -> bool:
        return False

    monkeypatch.setattr(storage, "_append_session_goal_state", _fail_goal_state_write)
    with pytest.raises(OSError, match="session-goal state"):
        storage.flush_session_goal_control_state(session)

    restored = JsonlSessionRepo().load_session(session.session_id)

    assert restored is not None
    assert restored[RestoreContextKey.SESSION_GOAL_STATE]["session_goal"] is None
    assert restored[RestoreContextKey.TASK_PLAN_STATE] == {}


def test_goal_control_sidecar_is_durable_and_acknowledged(storage_home: Path) -> None:
    storage = JsonlSessionStore()
    session = _session()
    storage.open_session(session)
    storage.append_turn(session, "chat", "start")
    records = [
        json.loads(line)
        for line in session_path(session.session_id).read_text(encoding="utf-8").splitlines()
    ]
    historical_entry_id = str(records[-1]["id"])
    storage.append_turn(session, "chat", "continue")
    records = [
        json.loads(line)
        for line in session_path(session.session_id).read_text(encoding="utf-8").splitlines()
    ]
    control_target_entry_id = str(records[-1]["id"])

    control_id = storage.append_session_goal_control(session.session_id, "goal_clear")

    loaded = JsonlSessionRepo().load_session(session.session_id)
    assert loaded is not None
    assert loaded[RestoreContextKey.SESSION_GOAL_CONTROLS] == [
        {"control_id": control_id, "reason": "goal_clear"}
    ]
    historical = JsonlSessionRepo().load_session(f"{session.session_id}:{historical_entry_id[:8]}")
    assert historical is not None
    assert historical[RestoreContextKey.SESSION_GOAL_CONTROLS] == []
    target_snapshot = JsonlSessionRepo().load_session(
        f"{session.session_id}:{control_target_entry_id[:8]}"
    )
    assert target_snapshot is not None
    assert target_snapshot[RestoreContextKey.SESSION_GOAL_CONTROLS] == []
    storage.append_message(
        session.session_id,
        role="user",
        content="alternate branch",
        parent_id=historical_entry_id,
    )
    alternate = JsonlSessionRepo().load_session(session.session_id)
    assert alternate is not None
    assert alternate[RestoreContextKey.SESSION_GOAL_CONTROLS] == []
    storage.complete_session_goal_control(session.session_id, control_id)
    reloaded = JsonlSessionRepo().load_session(session.session_id)
    assert reloaded is not None
    assert reloaded[RestoreContextKey.SESSION_GOAL_CONTROLS] == []


def test_goal_control_sidecar_does_not_reopen_a_closed_tip(storage_home: Path) -> None:
    storage = JsonlSessionStore()
    session = _session()
    storage.open_session(session)
    storage.append_turn(session, "chat", "start")
    storage.flush(session)
    storage.append_session_goal_control(session.session_id, "goal_clear")

    storage.flush(session)

    records = [
        json.loads(line)
        for line in session_path(session.session_id).read_text(encoding="utf-8").splitlines()
    ]
    assert sum(record.get("type") == "leaf" for record in records) == 1


def test_goal_control_write_failure_is_not_suppressed(storage_home: Path) -> None:
    with pytest.raises(OSError, match="Could not persist session-goal control"):
        JsonlSessionStore().append_session_goal_control("missing-session", "goal_clear")


def test_flush_parses_the_session_file_once(
    storage_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Closing a session must not re-parse the whole transcript per append.

    Both intervening appends write records the counts ignore — an
    ``accumulated_context`` record and plain ``message`` records, neither a
    ``turn_stub`` — so re-reading the file after each one bought nothing and
    cost two extra full passes on the exit path.
    """
    # Arrange
    storage = JsonlSessionStore()
    session = _session(
        accumulated_context={"cluster": "prod"},
        messages=[("user", "hello")],
    )
    storage.open_session(session)
    _seed_turns(storage, session)

    reads: list[str] = []
    real_read_records = JsonlSessionStore._read_records

    def _counting_read(path: Path) -> list[dict[str, Any]]:
        reads.append(str(path))
        return real_read_records(path)

    monkeypatch.setattr(JsonlSessionStore, "_read_records", staticmethod(_counting_read))

    # Act
    storage.flush(session)

    # Assert
    assert len(reads) == 1, f"flush parsed the session file {len(reads)} times"


@pytest.mark.skipif(os.name != "posix", reason="POSIX file modes")
def test_session_transcript_is_readable_by_its_owner_only(storage_home: Path) -> None:
    session = _session("sess-private")
    JsonlSessionStore().open_session(session)
    assert stat.S_IMODE(session_path("sess-private").stat().st_mode) == 0o600


@pytest.mark.parametrize("with_turn_stub", [False, True])
def test_flush_persists_chat_when_only_debug_system_prompt_exists(
    storage_home: Path, with_turn_stub: bool
) -> None:
    """A diagnostic system prompt must not suppress flushing conversation messages."""
    from infrastructure.observability.trace.prompts import persist_turn_system_prompt

    storage = JsonlSessionStore()
    session = _session(messages=[("user", "hello"), ("assistant", "world")])
    session.store = storage
    storage.open_session(session)
    if with_turn_stub:
        storage.append_turn(session, "chat", "hello")
    persist_turn_system_prompt(session, phase="action_agent", system_prompt="system prompt")

    storage.flush(session)

    records = [
        json.loads(line)
        for line in session_path(session.session_id).read_text(encoding="utf-8").splitlines()
    ]
    chat_messages = [
        (rec.get("role"), rec.get("content"))
        for rec in records
        if rec.get("type") == "message"
        and not (
            isinstance(rec.get("metadata"), dict)
            and rec["metadata"].get("debug") == "system_prompt"
        )
    ]
    assert chat_messages == [("user", "hello"), ("assistant", "world")]
    assert any(
        rec.get("type") == "message"
        and rec.get("role") == "system"
        and rec.get("metadata", {}).get("debug") == "system_prompt"
        for rec in records
    )


def test_flush_appends_only_unpersisted_turns_alongside_debug_prompt(
    storage_home: Path,
) -> None:
    """Existing chat messages are not duplicated, while later turns still flush."""
    storage = JsonlSessionStore()
    session = _session(
        messages=[
            ("user", "turn 1"),
            ("assistant", "reply 1"),
            ("user", "turn 2"),
            ("assistant", "reply 2"),
        ]
    )
    storage.open_session(session)
    storage.append_message(
        session.session_id,
        role="system",
        content="system prompt",
        metadata={"kind": "action_agent", "debug": "system_prompt"},
    )
    storage.append_turn_detail(session.session_id, "chat", "turn 1", response="reply 1")

    storage.flush(session)
    storage.reopen_session(session.session_id)
    storage.flush(session)

    loaded = JsonlSessionRepo().load_session(session.session_id)
    assert loaded is not None
    assert loaded[RestoreContextKey.CLI_AGENT_MESSAGES] == [
        ("user", "turn 1"),
        ("assistant", "reply 1"),
        ("user", "turn 2"),
        ("assistant", "reply 2"),
    ]


def test_flush_persists_chat_when_non_debug_system_message_exists(storage_home: Path) -> None:
    """A non-debug system message without chat history still allows flushing chat."""
    storage = JsonlSessionStore()
    session = _session(messages=[("user", "hello"), ("assistant", "world")])
    storage.open_session(session)
    storage.append_message(
        session.session_id,
        role="system",
        content="operator note",
        metadata={"kind": "notice"},
    )

    storage.flush(session)

    loaded = JsonlSessionRepo().load_session(session.session_id)
    assert loaded is not None
    assert loaded[RestoreContextKey.CLI_AGENT_MESSAGES] == [
        ("user", "hello"),
        ("assistant", "world"),
    ]


def test_flush_does_not_repeat_compaction_history_on_restore(storage_home: Path) -> None:
    """Compaction already saved the kept turns; flush must write only later turns."""
    from core.state.transcript_window import SESSION_SUMMARY_PREFIX

    summary = "Checkout was slow."
    kept = [("user", "still failing"), ("assistant", "Checking p99.")]
    extra = [("user", "retry it"), ("assistant", "Rerunning.")]
    live = [("assistant", f"{SESSION_SUMMARY_PREFIX}{summary}"), *kept, *extra]
    storage = JsonlSessionStore()
    session = _session(messages=live)
    storage.open_session(session)
    storage.append_message(
        session.session_id,
        role="system",
        content="system prompt",
        metadata={"kind": "action_agent", "debug": "system_prompt"},
    )
    storage.append_compaction(
        session.session_id,
        summary=summary,
        first_kept_entry_id="kept-1",
        before_chars=80,
        after_chars=40,
        replacement_messages=[[role, text] for role, text in kept],
    )

    storage.flush(session)

    loaded = JsonlSessionRepo().load_session(session.session_id)
    assert loaded is not None
    restored = loaded[RestoreContextKey.CLI_AGENT_MESSAGES]
    assert restored == live
    assert sum(1 for _role, text in restored if text == "still failing") == 1


def test_flush_keeps_chat_and_evidence_after_two_text_compactions(
    storage_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two text-only compactions must preserve kept turns and tool evidence on restore."""
    from config.constants.conversation_history import OPENSRE_STRUCTURED_HISTORY_ENV
    from core.agent_harness.turns.structured_history import build_turn_evidence
    from core.agent_harness.turns.transcript_compaction import compact_session_branch

    monkeypatch.setenv(OPENSRE_STRUCTURED_HISTORY_ENV, "0")
    storage = JsonlSessionStore()
    messages: list[tuple[str, str]] = []
    evidence = []
    for index in range(10):
        user_text = f"check run {index} " + "y" * 180
        reply = f"Run {index} failed. " + "z" * 180
        tool_items = (
            {
                "kind": "assistant",
                "text": "",
                "tool_calls": [{"id": f"call_{index}", "name": "github_cli", "input": {}}],
            },
            {
                "kind": "tool_results",
                "results": [
                    {
                        "id": f"call_{index}",
                        "name": "github_cli",
                        "content": f"run-{index} failed",
                    }
                ],
            },
        )
        messages.extend([("user", user_text), ("assistant", reply)])
        evidence.append(build_turn_evidence(user_text, reply, tool_items))

    session = _session(messages=messages)
    session.agent.turn_evidence = evidence
    session.store = storage
    storage.open_session(session)
    storage.append_message(
        session.session_id,
        role="system",
        content="system prompt",
        metadata={"kind": "action_agent", "debug": "system_prompt"},
    )

    assert compact_session_branch(session) is not None
    assert compact_session_branch(session) is not None
    live = list(session.agent.messages)
    kept_user = [text for role, text in live if role == "user"]
    storage.flush(session)

    loaded = JsonlSessionRepo().load_session(session.session_id)
    assert loaded is not None
    assert loaded[RestoreContextKey.CLI_AGENT_MESSAGES] == live
    restored_evidence = loaded[RestoreContextKey.TURN_EVIDENCE]
    assert [item["user_text"] for item in restored_evidence] == kept_user
    assert any("run-" in str(item.get("items")) for item in restored_evidence)


def test_flush_appends_only_new_turn_after_window_compaction(storage_home: Path) -> None:
    """In-memory sliding-window overflow after a prior flush must not drop or duplicate."""
    from core.state.transcript_window import SESSION_SUMMARY_PREFIX

    storage = JsonlSessionStore()
    session = _session(
        messages=[
            ("assistant", f"{SESSION_SUMMARY_PREFIX}Earlier summary"),
            ("user", "turn 2"),
            ("assistant", "reply 2"),
            ("user", "turn 3"),
            ("assistant", "reply 3"),
        ]
    )
    storage.open_session(session)
    for role, content in (
        ("user", "turn 1"),
        ("assistant", "reply 1"),
        ("user", "turn 2"),
        ("assistant", "reply 2"),
    ):
        storage.append_message(session.session_id, role=role, content=content)

    storage.flush(session)

    loaded = JsonlSessionRepo().load_session(session.session_id)
    assert loaded is not None
    assert loaded[RestoreContextKey.CLI_AGENT_MESSAGES] == [
        ("user", "turn 1"),
        ("assistant", "reply 1"),
        ("user", "turn 2"),
        ("assistant", "reply 2"),
        ("user", "turn 3"),
        ("assistant", "reply 3"),
    ]


def test_flush_preserves_summary_and_window_when_window_compaction_has_no_overlap(
    storage_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spanning a full window between flushes must keep summary and kept turns on resume."""
    from config.constants.conversation_history import OPENSRE_STRUCTURED_HISTORY_ENV
    from core.agent_harness.session.persistence.contracts import (
        is_debug_system_prompt_record,
        plan_conversation_flush,
        unpersisted_conversation_messages,
    )
    from core.state import MutableAgentState
    from core.state.transcript_window import SESSION_SUMMARY_PREFIX
    from infrastructure.observability.trace.prompts import persist_turn_system_prompt

    monkeypatch.setenv(OPENSRE_STRUCTURED_HISTORY_ENV, "0")
    storage = JsonlSessionStore()
    session = _session()
    session.agent = MutableAgentState(messages=[("user", "turn 0"), ("assistant", "reply 0")])
    session.store = storage
    storage.open_session(session)
    storage.append_turn(session, "chat", "turn 0")
    persist_turn_system_prompt(session, phase="action_agent", system_prompt="system prompt")
    storage.flush(session)

    storage.reopen_session(session.session_id)
    storage.append_turn(session, "chat", "goal turn 1")
    for index in range(1, 15):
        persist_turn_system_prompt(
            session, phase="action_agent", system_prompt=f"system prompt {index}"
        )
        session.agent.record_turn(f"goal turn {index}", f"goal reply {index}")

    expected_live = list(session.agent.messages)
    assert expected_live[0][0] == "assistant"
    assert expected_live[0][1].startswith(SESSION_SUMMARY_PREFIX)
    assert "turn 0" in expected_live[0][1]
    assert len(expected_live) == 23

    records = [
        json.loads(line)
        for line in session_path(session.session_id).read_text(encoding="utf-8").splitlines()
    ]
    assert unpersisted_conversation_messages(expected_live, records) == expected_live

    storage.flush(session)
    loaded = JsonlSessionRepo().load_session(session.session_id)
    assert loaded is not None
    assert loaded[RestoreContextKey.CLI_AGENT_MESSAGES] == expected_live

    # Subsequent flush without new conversation turns stays idempotent even with a reopened tip.
    post_flush_records = [
        json.loads(line)
        for line in session_path(session.session_id).read_text(encoding="utf-8").splitlines()
    ]
    assert plan_conversation_flush(expected_live, post_flush_records).messages == ()
    assert plan_conversation_flush(expected_live, post_flush_records).compaction_summary is None
    storage.reopen_session(session.session_id)
    storage.append_turn(session, "slash", "/status")
    storage.flush(session)
    reloaded = JsonlSessionRepo().load_session(session.session_id)
    assert reloaded is not None
    assert reloaded[RestoreContextKey.CLI_AGENT_MESSAGES] == expected_live

    # Adding one turn after a no-overlap flush appends cleanly without losing summary context.
    storage.reopen_session(session.session_id)
    storage.append_turn(session, "chat", "goal turn 15")
    session.agent.record_turn("goal turn 15", "goal reply 15")
    storage.flush(session)

    resumed_state = MutableAgentState()
    after_one = JsonlSessionRepo().load_session(session.session_id)
    assert after_one is not None
    resumed_state.messages = after_one[RestoreContextKey.CLI_AGENT_MESSAGES]
    assert resumed_state.messages == session.agent.messages

    # Spanning a second full window between flushes also survives cleanly.
    storage.reopen_session(session.session_id)
    storage.append_turn(session, "chat", "goal turn 16")
    for index in range(16, 30):
        session.agent.record_turn(f"goal turn {index}", f"goal reply {index}")
    second_expected = list(session.agent.messages)
    storage.flush(session)
    after_two = JsonlSessionRepo().load_session(session.session_id)
    assert after_two is not None
    assert after_two[RestoreContextKey.CLI_AGENT_MESSAGES] == second_expected
    assert all(
        rec.get("role") != "system" or is_debug_system_prompt_record(rec)
        for rec in [
            json.loads(line)
            for line in session_path(session.session_id).read_text(encoding="utf-8").splitlines()
        ]
    )
