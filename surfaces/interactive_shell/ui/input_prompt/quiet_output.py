"""Keep an idle prompt from writing to the terminal.

prompt_toolkit ends every render with an attribute reset, so a redraw that
changed nothing still sends ``ESC[0m``. The prompt redraws on a timer, and a
terminal treats bytes arriving in a background tab as activity: the tab showed
a busy indicator for as long as the shell sat idle. A flush that holds nothing
but resets is dropped instead.
"""

from __future__ import annotations

from typing import Any

from prompt_toolkit.output.vt100 import Vt100_Output

_RESET = "\x1b[0m"


def _is_only_resets(chunks: list[str]) -> bool:
    return bool(chunks) and not "".join(chunks).replace(_RESET, "")


def drop_idle_resets(output: Any) -> None:
    """Make ``output`` skip flushes that carry only attribute resets."""
    target = output if isinstance(output, Vt100_Output) else getattr(output, "vt100_output", None)
    if not isinstance(target, Vt100_Output):
        return
    flush = target.flush

    def _flush() -> None:
        pending = getattr(target, "_buffer", None)
        if isinstance(pending, list) and _is_only_resets(pending):
            pending.clear()
            return
        flush()

    # Instance attribute: the renderer calls ``output.flush()`` on this object.
    target.flush = _flush  # type: ignore[method-assign]


__all__ = ["drop_idle_resets"]
