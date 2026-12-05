"""Terminal tab title and working/idle/waiting indicator for the interactive shell.

The tab title reads ``<session> - OpenSRE`` once the session has something to
name it by, and ``OpenSRE`` until then. Under iTerm2 the tab also carries a
small coloured dot and a status word (Idle, Working…, Waiting) through its tab
status escape (OSC 21337). Terminals that draw a progress ring on the tab
(OSC 9;4) show an indeterminate one while a turn runs. Everything is written on a change
only: a terminal treats bytes arriving in a background tab as activity, so a
status that repainted on a timer would mark the tab busy by itself.
"""

from __future__ import annotations

import enum
import os
import sys
import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from config.constants import (
    DUMB_TERMINAL_TYPES,
    GHOSTTY_PROGRAM,
    ITERM_PROGRAM,
    PRODUCT_DISPLAY_NAME,
    TERM_PROGRAM_ENV,
    TERM_PROGRAM_VERSION_ENV,
    TERMINAL_TYPE_ENV,
    WINDOWS_TERMINAL_SESSION_ENV,
)


class TabState(enum.Enum):
    """What the shell is doing, as the tab shows it."""

    IDLE = "idle"
    WORKING = "working"
    WAITING = "waiting"


@dataclass(frozen=True)
class _Indicator:
    status: str
    dot: str
    text: str


# The dot, word and colours a coding agent's tab already uses in iTerm2, so an
# OpenSRE tab reads the same beside one.
_INDICATORS: dict[TabState, _Indicator] = {
    TabState.IDLE: _Indicator("Idle", "#00d75f", "#888888"),
    TabState.WORKING: _Indicator("Working\N{HORIZONTAL ELLIPSIS}", "#ff9500", "#ff9500"),
    TabState.WAITING: _Indicator("Waiting", "#5f87ff", "#5f87ff"),
}

SESSION_LABEL_MAX_CHARS = 40

# xterm title stack: the title the user's shell set comes back on exit.
_PUSH_TITLE = "\x1b[22;0t"
_POP_TITLE = "\x1b[23;0t"
_STATUS_CLEAR = "\x1b]21337;indicator=;status=;status-color=\x07"
_PROGRESS_INDETERMINATE = "\x1b]9;4;3;\x07"
_PROGRESS_CLEAR = "\x1b]9;4;0;\x07"


def supports_status_dot(env: Mapping[str, str]) -> bool:
    """Whether the hosting terminal draws a tab status dot and word (OSC 21337)."""
    return env.get(TERM_PROGRAM_ENV, "") == ITERM_PROGRAM


# Older iTerm2 reads any OSC 9 as "post a notification" and would show the
# progress payload as a banner; the tab ring arrived in this release.
_ITERM_PROGRESS_MIN_VERSION = (3, 6, 6)


def _version_tuple(raw: str) -> tuple[int, ...]:
    parts: list[int] = []
    for piece in raw.split("."):
        digits = "".join(ch for ch in piece if ch.isdigit())
        if not digits:
            break
        parts.append(int(digits))
    return tuple(parts)


def supports_progress_ring(env: Mapping[str, str]) -> bool:
    """Whether the hosting terminal draws OSC 9;4 progress instead of misreading it."""
    if env.get(WINDOWS_TERMINAL_SESSION_ENV):
        return True
    program = env.get(TERM_PROGRAM_ENV, "")
    if program == GHOSTTY_PROGRAM:
        return True
    if program == ITERM_PROGRAM:
        version = _version_tuple(env.get(TERM_PROGRAM_VERSION_ENV, ""))
        return version >= _ITERM_PROGRESS_MIN_VERSION
    return False


def supports_tab_title(env: Mapping[str, str]) -> bool:
    """Whether stdout is a terminal that takes title escapes rather than printing them."""
    stream = sys.__stdout__
    if stream is None or not stream.isatty():
        return False
    if env.get(TERMINAL_TYPE_ENV, "") in DUMB_TERMINAL_TYPES:
        return False
    # The legacy Windows console prints escapes it does not understand.
    return sys.platform != "win32" or bool(env.get(WINDOWS_TERMINAL_SESSION_ENV))


def clean_session_label(label: str) -> str:
    """One short printable line, safe to place inside a title escape.

    Session names come from user and model text. A control character would end
    the escape early and hand the rest of the name to the terminal as commands.
    """
    printable = "".join(" " if unicodedata.category(ch)[0] == "C" else ch for ch in label)
    collapsed = " ".join(printable.split())
    if len(collapsed) <= SESSION_LABEL_MAX_CHARS:
        return collapsed
    return collapsed[: SESSION_LABEL_MAX_CHARS - 1].rstrip() + "\N{HORIZONTAL ELLIPSIS}"


def _write_to_terminal(data: str) -> None:
    # The real stream: ``sys.stdout`` is a line-buffering proxy while the prompt runs.
    stream = sys.__stdout__
    if stream is None:
        return
    try:
        stream.write(data)
        stream.flush()
    except (OSError, ValueError):
        return


def _title_text(label: str) -> str:
    return f"{label} - {PRODUCT_DISPLAY_NAME}" if label else PRODUCT_DISPLAY_NAME


def _status_escape(state: TabState) -> str:
    indicator = _INDICATORS[state]
    return (
        f"\x1b]21337;indicator={indicator.dot};status={indicator.status}"
        f";status-color={indicator.text}\x07"
    )


class TabStatus:
    """Owns the tab title and status indicator from shell start to exit."""

    def __init__(
        self,
        *,
        env: Mapping[str, str] | None = None,
        enabled: bool | None = None,
        write: Callable[[str], None] = _write_to_terminal,
    ) -> None:
        resolved_env = os.environ if env is None else env
        self._enabled = supports_tab_title(resolved_env) if enabled is None else enabled
        self._status_dot = supports_status_dot(resolved_env)
        self._progress = supports_progress_ring(resolved_env)
        self._write = write
        self._open = False
        self._state: TabState | None = None
        self._title: str | None = None

    def open(self) -> None:
        """Save the current title and show the idle state."""
        if not self._enabled or self._open:
            return
        self._open = True
        self._write(_PUSH_TITLE + self._changes(TabState.IDLE, ""))

    def update(self, state: TabState, session_label: str = "") -> None:
        """Show ``state`` and the session's name; an unchanged tab writes nothing."""
        if not self._open:
            return
        out = self._changes(state, session_label)
        if out:
            self._write(out)

    def _changes(self, state: TabState, session_label: str) -> str:
        """Escapes that move the tab to ``state`` and ``session_label``; empty when it is there."""
        out = ""
        title = _title_text(clean_session_label(session_label))
        if title != self._title:
            self._title = title
            out += f"\x1b]0;{title}\x07"
        if state is not self._state:
            out += self._state_escapes(self._state, state)
            self._state = state
        return out

    def _state_escapes(self, previous: TabState | None, state: TabState) -> str:
        # The ring is dismissed before the status is set: iTerm2 expires a tab
        # status when progress ends, and would take the new one with it.
        out = _PROGRESS_CLEAR if self._progress and previous is TabState.WORKING else ""
        if self._status_dot:
            out += _status_escape(state)
        if self._progress and state is TabState.WORKING:
            out += _PROGRESS_INDETERMINATE
        return out

    def close(self) -> None:
        """Dismiss the indicator and restore the title the shell had before."""
        if not self._open:
            return
        out = _PROGRESS_CLEAR if self._progress and self._state is TabState.WORKING else ""
        if self._status_dot:
            out += _STATUS_CLEAR
        self._open = False
        self._state = None
        self._title = None
        self._write(out + _POP_TITLE)


__all__ = [
    "SESSION_LABEL_MAX_CHARS",
    "TabState",
    "TabStatus",
    "clean_session_label",
    "supports_progress_ring",
    "supports_status_dot",
    "supports_tab_title",
]
