from __future__ import annotations

import pytest

from infrastructure.terminal.tab_status import (
    SESSION_LABEL_MAX_CHARS,
    TabState,
    TabStatus,
    clean_session_label,
)

_ITERM = {"TERM_PROGRAM": "iTerm.app", "TERM_PROGRAM_VERSION": "3.7.9"}
_IDLE = "\x1b]21337;indicator=#00d75f;status=Idle;status-color=#888888\x07"
_WORKING = "\x1b]21337;indicator=#ff9500;status=Working…;status-color=#ff9500\x07"
_WAITING = "\x1b]21337;indicator=#5f87ff;status=Waiting;status-color=#5f87ff\x07"
_RING = "\x1b]9;4;3;\x07"
_RING_OFF = "\x1b]9;4;0;\x07"
_CLEAR = "\x1b]21337;indicator=;status=;status-color=\x07"


def _status(env: dict[str, str]) -> tuple[TabStatus, list[str]]:
    written: list[str] = []
    return TabStatus(env=env, enabled=True, write=written.append), written


def test_tab_writes_only_on_a_change_and_restores_the_title() -> None:
    """A write per change, never per tick: idle bytes mark a background tab busy."""
    status, written = _status(_ITERM)

    status.update(TabState.WORKING)  # before open: the tab is not ours yet
    assert written == []

    status.open()
    status.update(TabState.IDLE)
    status.update(TabState.WORKING, "fix the flaky deploy")
    status.update(TabState.WORKING, "fix the flaky deploy")
    status.update(TabState.WAITING, "fix the flaky deploy")
    status.update(TabState.IDLE, "fix the flaky deploy")
    status.close()
    status.close()

    assert written == [
        "\x1b[22;0t\x1b]0;OpenSRE\x07" + _IDLE,
        "\x1b]0;fix the flaky deploy - OpenSRE\x07" + _WORKING + _RING,
        # Ring off first: iTerm2 expires a tab status when progress ends.
        _RING_OFF + _WAITING,
        _IDLE,
        _CLEAR + "\x1b[23;0t",
    ]


def test_tab_is_silent_when_stdout_is_not_a_terminal() -> None:
    written: list[str] = []
    status = TabStatus(env=_ITERM, enabled=False, write=written.append)
    status.open()
    status.update(TabState.WORKING, "anything")
    status.close()
    assert written == []


@pytest.mark.parametrize(
    ("env", "dot", "ring"),
    [
        (_ITERM, True, True),
        # Older iTerm2 posts any OSC 9 as a notification banner.
        ({"TERM_PROGRAM": "iTerm.app", "TERM_PROGRAM_VERSION": "3.5.14"}, True, False),
        ({"TERM_PROGRAM": "iTerm.app"}, True, False),
        ({"TERM_PROGRAM": "ghostty"}, False, True),
        ({"WT_SESSION": "abc"}, False, True),
        ({"TERM_PROGRAM": "Apple_Terminal"}, False, False),
        ({"TERM_PROGRAM": "tmux"}, False, False),
        ({}, False, False),
    ],
)
def test_each_terminal_gets_only_the_indicator_it_draws(
    env: dict[str, str], dot: bool, ring: bool
) -> None:
    """An escape a terminal does not know can surface as a banner or as text."""
    status, written = _status(env)
    status.open()
    status.update(TabState.WORKING)
    status.close()
    sent = "".join(written)
    assert ("\x1b]21337;" in sent) is dot
    assert ("\x1b]9;4;3;" in sent) is ring
    # Whatever was raised is dismissed on the way out.
    assert ("\x1b]9;4;0;" in sent) is ring
    assert sent.endswith((_CLEAR if dot else "") + "\x1b[23;0t")


def test_session_name_cannot_break_out_of_the_title_escape() -> None:
    """Names come from user and model text; a BEL or ESC would end the escape early."""
    hostile = "deploy\x07\x1b]0;pwned\x1b\\\nsecond line\x9c"
    cleaned = clean_session_label(hostile)
    assert cleaned == "deploy ]0;pwned \\ second line"

    status, written = _status({})
    status.open()
    status.update(TabState.IDLE, hostile)
    assert written[-1] == f"\x1b]0;{cleaned} - OpenSRE\x07"

    long = clean_session_label("word " * 40)
    assert len(long) == SESSION_LABEL_MAX_CHARS and long.endswith("…")
