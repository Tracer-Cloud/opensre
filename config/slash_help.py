"""Recognise a slash command line that only asks how the command is used."""

from __future__ import annotations

HELP_FLAGS: frozenset[str] = frozenset({"--help", "-h"})
_HELP_WORD = "help"


def is_help_request(args: list[str]) -> bool:
    """Whether ``args`` is a lone help word or help flag (``/loops help``, ``/mcp -h``)."""
    if len(args) != 1:
        return False
    arg = args[0].lower()
    return arg == _HELP_WORD or arg in HELP_FLAGS


__all__ = ["HELP_FLAGS", "is_help_request"]
