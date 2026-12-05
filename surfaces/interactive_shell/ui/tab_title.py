"""What the terminal tab shows for the running shell: its state and session name."""

from __future__ import annotations

from core.agent_harness.spi.session_state import CHAT_KINDS
from infrastructure.terminal.tab_status import TabState
from surfaces.interactive_shell.runtime.core.state import ReplState, SpinnerState
from surfaces.interactive_shell.session import Session


def tab_session_label(session: Session) -> str:
    """The session's name for the tab: its first request, as ``/sessions`` titles it.

    Empty until the session has one; a resumed session shows the name it was
    resumed from in the meantime.
    """
    for entry in session.history:
        if entry.get("type") in CHAT_KINDS:
            text = str(entry.get("text") or "").strip()
            if text and not text.startswith("/"):
                return text
    return session.resumed_from_name


def tab_state(state: ReplState, spinner: SpinnerState) -> TabState:
    """Waiting on an approval outranks working: the turn cannot move until the user answers."""
    if state.is_awaiting_confirmation():
        return TabState.WAITING
    return TabState.WORKING if spinner.streaming else TabState.IDLE


__all__ = ["tab_session_label", "tab_state"]
