from __future__ import annotations

import io

from prompt_toolkit.output.vt100 import Vt100_Output

from surfaces.interactive_shell.ui.input_prompt.quiet_output import drop_idle_resets


class _Tty(io.StringIO):
    def isatty(self) -> bool:
        return True

    def fileno(self) -> int:
        raise io.UnsupportedOperation


def test_a_redraw_that_changed_nothing_writes_nothing() -> None:
    """An unchanged frame is only attribute resets; those must not reach the terminal."""
    stream = _Tty()
    output = Vt100_Output(stream, lambda: None, term="xterm-256color")  # type: ignore[arg-type]
    drop_idle_resets(output)

    output.reset_attributes()
    output.reset_attributes()
    output.flush()
    assert stream.getvalue() == ""

    output.reset_attributes()
    output.write("hi")
    output.flush()
    assert stream.getvalue() == "\x1b[0mhi"

    # The dropped frame left nothing behind to ride along with the next one.
    output.flush()
    assert stream.getvalue() == "\x1b[0mhi"
