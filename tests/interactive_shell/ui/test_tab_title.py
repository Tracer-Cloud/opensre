from __future__ import annotations

from infrastructure.terminal.tab_status import TabState
from surfaces.interactive_shell.runtime.core.state import ReplState, SpinnerState, TurnPhase
from surfaces.interactive_shell.session import Session
from surfaces.interactive_shell.ui.tab_title import tab_session_label, tab_state


def test_tab_is_named_by_the_first_request_not_by_commands() -> None:
    session = Session()
    assert tab_session_label(session) == ""

    session.resumed_from_name = "yesterday's incident"
    session.history.append({"type": "slash", "text": "/model", "ok": True})
    assert tab_session_label(session) == "yesterday's incident"

    session.history.append({"type": "chat", "text": "why is checkout slow", "ok": True})
    session.history.append({"type": "chat", "text": "and the database?", "ok": True})
    assert tab_session_label(session) == "why is checkout slow"


def test_waiting_on_an_approval_outranks_working() -> None:
    state = ReplState()
    spinner = SpinnerState()
    assert tab_state(state, spinner) is TabState.IDLE

    spinner.start()
    assert tab_state(state, spinner) is TabState.WORKING

    state.phase = TurnPhase.AWAITING_CONFIRMATION
    assert tab_state(state, spinner) is TabState.WAITING
