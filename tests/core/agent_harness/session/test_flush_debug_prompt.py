"""Regression tests ensuring debug system prompts do not suppress flush."""

from __future__ import annotations

from types import SimpleNamespace

from core.agent_harness.session.persistence.memory import InMemorySessionStore


def test_memory_flush_persists_chat_messages_when_only_debug_system_prompt_exists() -> None:
    store = InMemorySessionStore()
    session_id = "s-debug-prompt"
    session = SimpleNamespace(
        session_id=session_id,
        started_at=0.0,
        accumulated_context={},
        agent=SimpleNamespace(messages=[("user", "hello"), ("assistant", "hi")]),
    )
    store.open_session(session)  # type: ignore[arg-type]
    store.append_message(
        session_id,
        role="system",
        content="diagnostic prompt",
        metadata={"kind": "turn", "debug": "system_prompt"},
    )

    store.flush(session)  # type: ignore[arg-type]

    records = store._files[session_id]
    chat_messages = [
        (rec.get("role"), rec.get("content"))
        for rec in records
        if rec.get("type") == "message"
        and (
            not isinstance(rec.get("metadata"), dict)
            or rec["metadata"].get("debug") != "system_prompt"
        )
    ]
    assert chat_messages == [("user", "hello"), ("assistant", "hi")]


def test_memory_flush_does_not_duplicate_existing_conversation_messages() -> None:
    store = InMemorySessionStore()
    session_id = "s-real-msg"
    session = SimpleNamespace(
        session_id=session_id,
        started_at=0.0,
        accumulated_context={},
        agent=SimpleNamespace(messages=[("user", "already saved")]),
    )
    store.open_session(session)  # type: ignore[arg-type]
    store.append_message(
        session_id,
        role="user",
        content="already saved",
        metadata={"kind": "chat"},
    )

    store.flush(session)  # type: ignore[arg-type]

    messages = [rec for rec in store._files[session_id] if rec.get("type") == "message"]
    assert len(messages) == 1
