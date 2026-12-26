"""Regression tests ensuring debug system prompts do not suppress flush."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.agent_harness.session.persistence.jsonl_store import JsonlSessionStore
from core.agent_harness.session.persistence.memory import InMemorySessionStore
from core.agent_harness.session.persistence.paths import session_path


def _chat_messages(records: list[dict[str, object]]) -> list[tuple[object, object]]:
    return [
        (rec.get("role"), rec.get("content"))
        for rec in records
        if rec.get("type") == "message"
        and (
            not isinstance(rec.get("metadata"), dict)
            or rec["metadata"].get("debug") != "system_prompt"
        )
    ]


def _make_session(session_id: str, messages: list[tuple[str, str]]) -> SimpleNamespace:
    return SimpleNamespace(
        session_id=session_id,
        started_at=0.0,
        accumulated_context={},
        agent=SimpleNamespace(messages=messages),
    )


def _new_jsonl_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> JsonlSessionStore:
    monkeypatch.setenv("OPENSRE_HOME", str(tmp_path))
    from config.constants import paths as paths_constants

    monkeypatch.setattr(paths_constants, "OPENSRE_HOME_DIR", tmp_path, raising=False)
    return JsonlSessionStore()


def _read_jsonl_records(session_id: str) -> list[dict[str, object]]:
    return [
        json.loads(line)
        for line in session_path(session_id).read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def test_memory_flush_persists_chat_messages_when_only_debug_system_prompt_exists() -> None:
    store = InMemorySessionStore()
    session_id = "s-debug-prompt"
    session = _make_session(session_id, [("user", "hello"), ("assistant", "hi")])
    store.open_session(session)  # type: ignore[arg-type]
    store.append_message(
        session_id,
        role="system",
        content="diagnostic prompt",
        metadata={"kind": "turn", "debug": "system_prompt"},
    )

    store.flush(session)  # type: ignore[arg-type]

    assert _chat_messages(store._files[session_id]) == [("user", "hello"), ("assistant", "hi")]


def test_memory_flush_does_not_duplicate_existing_conversation_messages() -> None:
    store = InMemorySessionStore()
    session_id = "s-real-msg"
    session = _make_session(session_id, [("user", "already saved")])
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


def test_jsonl_flush_persists_chat_messages_when_only_debug_system_prompt_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _new_jsonl_store(tmp_path, monkeypatch)
    session_id = "s-jsonl-debug-prompt"
    session = _make_session(session_id, [("user", "hello"), ("assistant", "hi")])
    store.open_session(session)  # type: ignore[arg-type]
    store.append_message(
        session_id,
        role="system",
        content="diagnostic prompt",
        metadata={"kind": "turn", "debug": "system_prompt"},
    )

    store.flush(session)  # type: ignore[arg-type]

    assert _chat_messages(_read_jsonl_records(session_id)) == [
        ("user", "hello"),
        ("assistant", "hi"),
    ]


def test_jsonl_flush_does_not_duplicate_existing_conversation_messages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _new_jsonl_store(tmp_path, monkeypatch)
    session_id = "s-jsonl-real-msg"
    session = _make_session(session_id, [("user", "already saved")])
    store.open_session(session)  # type: ignore[arg-type]
    store.append_message(
        session_id,
        role="system",
        content="diagnostic prompt",
        metadata={"kind": "turn", "debug": "system_prompt"},
    )
    store.append_message(
        session_id,
        role="user",
        content="already saved",
        metadata={"kind": "chat"},
    )

    store.flush(session)  # type: ignore[arg-type]

    assert _chat_messages(_read_jsonl_records(session_id)) == [("user", "already saved")]
