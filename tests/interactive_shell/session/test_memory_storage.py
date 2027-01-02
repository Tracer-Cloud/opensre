"""Tests for the in-memory session storage backend."""

from __future__ import annotations

import pytest

from core.agent_harness.session import InMemorySessionStore
from core.agent_harness.session.persistence.contracts import conversation_messages_from_records
from core.state.transcript_window import SESSION_SUMMARY_PREFIX
from infrastructure.observability.trace.prompts import persist_turn_system_prompt
from surfaces.interactive_shell.session import Session


def _session(storage: InMemorySessionStore) -> Session:
    return Session(store=storage)


def test_open_then_record_appends_turn() -> None:
    storage = InMemorySessionStore()
    session = _session(storage)
    storage.open_session(session)
    session.record("chat", "hello world")

    records = storage.read(session.session_id)
    assert records[0]["type"] == "session"
    assert records[0]["version"] == 2
    turns = [r for r in records if r["type"] == "custom_message"]
    assert turns[0]["custom_type"] == "turn_stub"
    assert turns[0]["kind"] == "chat"
    assert turns[0]["text"] == "hello world"


def test_record_noop_when_not_opened() -> None:
    storage = InMemorySessionStore()
    session = _session(storage)
    session.record("chat", "hi")  # no open_session
    assert storage.read(session.session_id) == []


def test_flush_writes_session_end_with_counts() -> None:
    storage = InMemorySessionStore()
    session = _session(storage)
    storage.open_session(session)
    session.record("chat", "q1")
    session.record("alert", "boom")
    storage.flush(session)

    leaf = storage.read(session.session_id)[-1]
    assert leaf["type"] == "leaf"
    assert leaf["total_turns"] == 2


def test_flush_deletes_empty_session() -> None:
    storage = InMemorySessionStore()
    session = _session(storage)
    storage.open_session(session)
    storage.flush(session)
    assert storage.read(session.session_id) == []


def test_flush_is_idempotent() -> None:
    storage = InMemorySessionStore()
    session = _session(storage)
    storage.open_session(session)
    session.record("chat", "hi")
    storage.flush(session)
    storage.flush(session)
    leaves = [r for r in storage.read(session.session_id) if r["type"] == "leaf"]
    assert len(leaves) == 1


def test_append_turn_detail_writes_message_entries() -> None:
    storage = InMemorySessionStore()
    session = _session(storage)
    storage.open_session(session)
    storage.append_turn_detail(session.session_id, "chat", "hello", response="hi")

    records = storage.read(session.session_id)
    messages = [r for r in records if r["type"] == "message"]
    assert [(r["role"], r["content"]) for r in messages] == [("user", "hello"), ("assistant", "hi")]


def test_append_tool_call_reopens_finalized_session() -> None:
    storage = InMemorySessionStore()
    session = _session(storage)
    storage.open_session(session)
    session.record("chat", "do a thing")
    storage.flush(session)
    storage.append_tool_call(session.session_id, tool="t", arguments={}, result="{}", ok=True)

    records = storage.read(session.session_id)
    assert any(r["type"] == "tool_call" for r in records)
    assert any(r["type"] == "tool_result" for r in records)


def test_flush_persists_chat_when_only_debug_system_prompt_exists() -> None:
    storage = InMemorySessionStore()
    session = _session(storage)
    storage.open_session(session)
    session.agent.messages = [("user", "hello"), ("assistant", "world")]
    persist_turn_system_prompt(session, phase="action_agent", system_prompt="system prompt")

    storage.flush(session)

    records = storage.read(session.session_id)
    assert conversation_messages_from_records(records) == [
        ("user", "hello"),
        ("assistant", "world"),
    ]
    assert any(
        rec.get("type") == "message"
        and rec.get("role") == "system"
        and rec.get("metadata", {}).get("debug") == "system_prompt"
        for rec in records
    )


def test_flush_appends_only_unpersisted_turns_without_duplicating_existing() -> None:
    storage = InMemorySessionStore()
    session = _session(storage)
    storage.open_session(session)
    session.agent.messages = [
        ("user", "turn 1"),
        ("assistant", "reply 1"),
        ("user", "turn 2"),
        ("assistant", "reply 2"),
    ]
    persist_turn_system_prompt(session, phase="action_agent", system_prompt="system prompt")
    storage.append_turn_detail(session.session_id, "chat", "turn 1", response="reply 1")

    storage.flush(session)
    storage.flush(session)

    assert conversation_messages_from_records(storage.read(session.session_id)) == [
        ("user", "turn 1"),
        ("assistant", "reply 1"),
        ("user", "turn 2"),
        ("assistant", "reply 2"),
    ]


def test_flush_does_not_repeat_compaction_history_and_survives_double_text_compact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from config.constants.conversation_history import OPENSRE_STRUCTURED_HISTORY_ENV
    from core.agent_harness.turns.transcript_compaction import compact_session_branch

    monkeypatch.setenv(OPENSRE_STRUCTURED_HISTORY_ENV, "0")
    storage = InMemorySessionStore()
    session = _session(storage)
    storage.open_session(session)
    messages: list[tuple[str, str]] = []
    for index in range(10):
        messages.append(("user", f"question {index} " + "y" * 200))
        messages.append(("assistant", f"answer {index} " + "z" * 200))
    session.agent.messages = messages
    persist_turn_system_prompt(session, phase="action_agent", system_prompt="system prompt")

    assert compact_session_branch(session) is not None
    assert compact_session_branch(session) is not None
    session.agent.messages.extend([("user", "after compact"), ("assistant", "saved once")])
    expected = list(session.agent.messages)
    storage.flush(session)

    restored = conversation_messages_from_records(storage.read(session.session_id))
    assert restored == expected
    assert restored[0][1].startswith(SESSION_SUMMARY_PREFIX)
    assert sum(1 for _role, text in restored if text == "after compact") == 1


def test_flush_preserves_window_compaction_after_full_window_turnover(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """InMemorySessionStore.flush preserves full-window goal runs with zero overlap."""
    from config.constants.conversation_history import OPENSRE_STRUCTURED_HISTORY_ENV
    from core.agent_harness.session.persistence.contracts import plan_conversation_flush

    monkeypatch.setenv(OPENSRE_STRUCTURED_HISTORY_ENV, "0")
    storage = InMemorySessionStore()
    session = _session(storage)
    storage.open_session(session)
    storage.append_turn(session, "chat", "turn 0")
    session.agent.record_turn("turn 0", "reply 0")
    persist_turn_system_prompt(session, phase="action_agent", system_prompt="system prompt")
    storage.flush(session)

    storage.append_turn(session, "chat", "goal turn 1")
    for index in range(1, 15):
        persist_turn_system_prompt(
            session, phase="action_agent", system_prompt=f"system prompt {index}"
        )
        session.agent.record_turn(f"goal turn {index}", f"goal reply {index}")

    expected = list(session.agent.messages)
    assert expected[0][1].startswith(SESSION_SUMMARY_PREFIX)
    assert "turn 0" in expected[0][1]

    storage.flush(session)
    assert conversation_messages_from_records(storage.read(session.session_id)) == expected

    # Idempotent repeat flush on both a closed tip and a reopened slash turn.
    plan = plan_conversation_flush(expected, storage.read(session.session_id))
    assert plan.messages == ()
    assert plan.compaction_summary is None
    storage.append_turn(session, "slash", "/status")
    storage.flush(session)
    assert conversation_messages_from_records(storage.read(session.session_id)) == expected

    storage.append_turn(session, "chat", "follow up")
    session.agent.record_turn("follow up", "still saved")
    storage.flush(session)
    restored = conversation_messages_from_records(storage.read(session.session_id))
    assert restored[-2:] == [("user", "follow up"), ("assistant", "still saved")]
    assert "goal turn 14" in str(restored)
