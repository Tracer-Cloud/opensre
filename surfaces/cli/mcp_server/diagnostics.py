"""Keep OpenSRE's own diagnostics off the MCP stdio wire.

On stdio, stdout carries only JSON-RPC frames. The CLI's debug printer writes
to stdout (Rich console or ``print``), so ``mcp serve`` replaces it with one
that writes the same messages to stderr, which MCP clients keep as the
server's log. The MCP SDK also diverts fd 1 while serving, but only where the
stream can be diverted; this does not depend on that.
"""

from __future__ import annotations

import sys

from infrastructure.observability import set_debug_printer
from infrastructure.observability.render.debug import verbose_output_enabled
from infrastructure.process.runtime_flags import is_debug, is_verbose


def _stderr_debug_print(message: str) -> None:
    if verbose_output_enabled() or is_verbose() or is_debug():
        print(f"DEBUG: {message}", file=sys.stderr, flush=True)


def route_diagnostics_to_stderr() -> None:
    """Send debug output to stderr for the life of this server process."""
    set_debug_printer(_stderr_debug_print)


__all__ = ["route_diagnostics_to_stderr"]
