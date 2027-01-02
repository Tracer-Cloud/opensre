"""Session persistence contracts for the interactive shell.

These protocols decouple the in-memory session object (:class:`Session`)
and the slash-command surfaces from any concrete persistence backend. Two
roles are kept deliberately separate, mirroring a storage-vs-repository split:

- :class:`SessionStore` — per-session lifecycle and entry writes for a single
  logical session (open, append, flush, reopen). Backends: JSONL (production)
  and in-memory (tests).
- :class:`SessionRepo` — cross-session queries over every stored session
  (list recent, load one for ``/resume``).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable

from config.constants.session_store import SYSTEM_PROMPT_DEBUG_METADATA_VALUE
from core.state import MutableAgentState, match_turn_evidence
from core.state.transcript_window import SESSION_SUMMARY_PREFIX, is_summary_message, summary_text


class RestoreContextKey(StrEnum):
    """Keys of the restore-context payload written by the repo and read on load.

    Shared here so the write side (``SessionRepo``) and the read side
    (``restore_context``) cannot drift: a rename lands in one spelling.
    """

    CLI_AGENT_MESSAGES = "cli_agent_messages"
    ACCUMULATED_CONTEXT = "accumulated_context"
    SESSION_GOAL_STATE = "session_goal_state"
    SESSION_GOAL_CONTROLS = "session_goal_controls"
    TASK_PLAN_STATE = "task_plan_state"
    PENDING_USER_CHOICE_STATE = "pending_user_choice_state"
    HISTORY = "history"
    TURN_EVIDENCE = "turn_evidence"


#: ``custom_message`` type of the per-turn evidence record (tool calls and
#: bounded results) that structured history replays on resume.
TURN_EVIDENCE_CUSTOM_TYPE = "turn_evidence"
#: Message ``metadata`` flag on a message ``/new`` copied in from the session it
#: rotated out of. That session already owns the turn, so memory extraction,
#: whose demo fence knows only this session's turns, skips it.
CARRIED_MESSAGE_METADATA_KEY = "carried"

# Turn kinds that represent user-initiated chat messages. Session.record()
# is called with the turn kind, not a normalized "chat" label, so this set must
# cover all kinds that produce conversational turns.
CHAT_KINDS: frozenset[str] = frozenset({"chat", "cli_agent", "follow_up"})

# A single JSONL entry carrying the goal and task-plan snapshots changed by a
# durable goal control.  Restore treats it as an atomic pair.
SESSION_GOAL_CONTROL_STATE_CUSTOM_TYPE = "session_goal_control_state"


def is_debug_system_prompt_record(record: Mapping[str, Any]) -> bool:
    """Return whether ``record`` is a diagnostic system-prompt trace entry."""
    if record.get("type") != "message":
        return False
    metadata = record.get("metadata")
    return (
        isinstance(metadata, Mapping)
        and metadata.get("debug") == SYSTEM_PROMPT_DEBUG_METADATA_VALUE
    )


def is_conversation_message_record(record: Mapping[str, Any]) -> bool:
    """Return whether ``record`` is a chat ``message`` entry (not a debug trace)."""
    return record.get("type") == "message" and not is_debug_system_prompt_record(record)


def conversation_messages_from_records(
    records: Sequence[Mapping[str, Any]],
) -> list[tuple[str, str]]:
    """Replay persisted user/assistant chat pairs, honoring compaction restarts."""
    messages: list[tuple[str, str]] = []
    for rec in records:
        if rec.get("type") == "compaction":
            summary = str(rec.get("summary") or "").strip()
            replacement = rec.get("replacement_messages")
            if isinstance(replacement, list):
                # The compaction recorded what it kept, so it replaces the
                # transcript so far instead of adding a summary beside it.
                messages = [("assistant", f"{SESSION_SUMMARY_PREFIX}{summary}")] if summary else []
                messages.extend(_compaction_replacement_pairs(replacement))
            elif summary:
                messages.append(("assistant", f"{SESSION_SUMMARY_PREFIX}{summary}"))
            continue
        if not is_conversation_message_record(rec):
            continue
        role = str(rec.get("role") or "")
        if role not in {"user", "assistant"}:
            continue
        content = str(rec.get("content") or "")
        if content:
            messages.append((role, content))
    return messages


@dataclass(frozen=True)
class ConversationFlushPlan:
    """Incremental writes needed to align persisted history with live state."""

    messages: tuple[tuple[str, str], ...] = ()
    compaction_summary: str | None = None
    replacement_messages: tuple[tuple[str, str], ...] = ()
    before_chars: int = 0
    after_chars: int = 0


def _pair_chars(messages: Sequence[tuple[str, str]]) -> int:
    return sum(len(role) + len(content) + 2 for role, content in messages)


def _estimate_tokens(chars: int) -> int:
    return max(1, chars // 4) if chars else 0


def plan_conversation_flush(
    live: Sequence[tuple[str, str]],
    records: Sequence[Mapping[str, Any]],
) -> ConversationFlushPlan:
    """Plan how ``flush`` persists live transcript updates onto ``records``."""
    if not live:
        return ConversationFlushPlan()
    live_pairs = [
        (role, content) for role, content in live if role in {"user", "assistant"} and content
    ]
    if not live_pairs:
        return ConversationFlushPlan()
    persisted = conversation_messages_from_records(records)
    if not persisted:
        return ConversationFlushPlan(messages=tuple(live_pairs))
    prefix_len = len(persisted)
    if live_pairs[:prefix_len] == persisted:
        return ConversationFlushPlan(messages=tuple(live_pairs[prefix_len:]))
    # In-memory window compaction replaces the oldest turns with a single
    # summary message without writing a compaction entry. Match any tail overlap
    # so only turns added after the last flush are appended; when compaction
    # folded every persisted turn out of the window, record a compaction
    # snapshot so neither the summary nor the kept exchanges disappear.
    if is_summary_message(live_pairs[0]):
        tail = live_pairs[1:]
        max_overlap = min(len(persisted), len(tail))
        for overlap in range(max_overlap, 0, -1):
            if persisted[-overlap:] == tail[:overlap]:
                return ConversationFlushPlan(messages=tuple(tail[overlap:]))
        summary = summary_text(live_pairs[0]).strip()
        if summary:
            return ConversationFlushPlan(
                compaction_summary=summary,
                replacement_messages=tuple(tail),
                before_chars=_pair_chars(persisted),
                after_chars=_pair_chars(live_pairs),
            )
        return ConversationFlushPlan(messages=tuple(live_pairs))
    return ConversationFlushPlan()


def unpersisted_conversation_messages(
    live: Sequence[tuple[str, str]],
    records: Sequence[Mapping[str, Any]],
) -> list[tuple[str, str]]:
    """Return live transcript pairs not yet represented in ``records``."""
    plan = plan_conversation_flush(live, records)
    if plan.compaction_summary is not None:
        return [
            ("assistant", f"{SESSION_SUMMARY_PREFIX}{plan.compaction_summary}"),
            *plan.replacement_messages,
        ]
    return list(plan.messages)


def persist_conversation_flush(
    session: SessionPersistenceSource,
    records: Sequence[Mapping[str, Any]],
    *,
    append_message: Callable[[str, str], Any],
    append_compaction: Callable[..., Any],
) -> bool:
    """Write unpersisted conversation messages or a window-compaction snapshot."""
    plan = plan_conversation_flush(session.agent.messages, records)
    if plan.compaction_summary is not None:
        evidence = getattr(session.agent, "turn_evidence", None)
        replacement_evidence: list[dict[str, Any]] | None = None
        if isinstance(evidence, Sequence) and not isinstance(evidence, (str, bytes)):
            matched = match_turn_evidence(plan.replacement_messages, evidence)
            replacement_evidence = [matched[index].to_json() for index in sorted(matched)]
        append_compaction(
            session.session_id,
            summary=plan.compaction_summary,
            first_kept_entry_id="",
            before_chars=plan.before_chars,
            after_chars=plan.after_chars,
            before_tokens=_estimate_tokens(plan.before_chars),
            after_tokens=_estimate_tokens(plan.after_chars),
            replacement_messages=[[role, content] for role, content in plan.replacement_messages],
            replacement_evidence=replacement_evidence,
        )
        return True
    for role, content in plan.messages:
        append_message(role, content)
    return bool(plan.messages)


def _compaction_replacement_pairs(raw: Sequence[Any]) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for item in raw:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            continue
        role, content = item
        if role in {"user", "assistant"} and isinstance(content, str) and content:
            pairs.append((role, content))
    return pairs


class SessionPersistenceSource(Protocol):
    """Fields a :class:`SessionStore` backend reads off a live session."""

    session_id: str
    started_at: float
    agent: MutableAgentState
    accumulated_context: dict[str, Any]


@runtime_checkable
class SessionStore(Protocol):
    """Per-session persistence backend for one logical session."""

    def open_session(self, session: SessionPersistenceSource) -> None:
        raise NotImplementedError

    def append_turn(self, session: SessionPersistenceSource, kind: str, text: str) -> None:
        raise NotImplementedError

    def append_session_name(self, session_id: str, name: str) -> str:
        """Append a session-name override; an empty name restores the derived title."""

    def append_turn_detail(
        self,
        session_id: str,
        kind: str,
        prompt: str,
        *,
        response: str | None = None,
        turn_id: str | None = None,
        model: str | None = None,
        provider: str | None = None,
        latency_ms: int | None = None,
        system_prompt: str | None = None,
    ) -> None:
        raise NotImplementedError

    def append_tool_call(
        self,
        session_id: str,
        *,
        tool: str,
        arguments: dict[str, Any],
        result: str,
        ok: bool,
        source: str | None = None,
        tool_call_id: str | None = None,
        sidecar: bool = False,
    ) -> None:
        """Record one executed tool call; with ``tool_call_id`` it commits a WAL intent."""

    def append_tool_intent(
        self,
        session_id: str,
        *,
        tool: str,
        arguments: dict[str, Any],
        tool_call_id: str,
        seq: int,
        user_text: str | None = None,
    ) -> str:
        """Durably record a tool call about to execute (WAL intent, fsynced)."""

    def append_tool_update(
        self,
        session_id: str,
        *,
        tool: str,
        update: Any,
        tool_call_id: str | None = None,
    ) -> str:
        raise NotImplementedError

    def append_compaction(
        self,
        session_id: str,
        *,
        summary: str,
        first_kept_entry_id: str,
        before_chars: int,
        after_chars: int,
        before_tokens: int | None = None,
        after_tokens: int | None = None,
        replacement_messages: list[list[str]] | None = None,
        replacement_evidence: list[dict[str, Any]] | None = None,
    ) -> str:
        """Record a compaction; with replacements, it restarts the transcript on resume."""

    def flush(self, session: SessionPersistenceSource) -> None:
        raise NotImplementedError

    def flush_session_goal_control_state(self, session: SessionPersistenceSource) -> None:
        """Persist every resumable state field changed by a goal control."""

    def append_session_goal_control(self, session_id: str, reason: str) -> str:
        """Durably record a goal control and return its acknowledgement id."""

    def complete_session_goal_control(self, session_id: str, control_id: str) -> None:
        """Durably mark one recorded goal control as applied."""

    def reopen_session(self, session_id: str) -> None:
        raise NotImplementedError


@runtime_checkable
class SessionRepo(Protocol):
    """Cross-session query/lifecycle surface over all stored sessions."""

    def load_recent(
        self,
        n: int = 20,
        *,
        require_conversation: bool = False,
    ) -> list[dict[str, Any]]:
        """Return recent sessions, optionally counting only conversations toward ``n``."""

    def count_prefix_matches(self, prefix: str) -> int:
        raise NotImplementedError

    def load_session(self, session_id_prefix: str) -> dict[str, Any] | None:
        raise NotImplementedError
