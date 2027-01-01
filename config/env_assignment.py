"""Parse and load ``KEY=value`` / ``export KEY=value`` assignment lines in ``.env`` files.

A leaf so the writer (:mod:`config.env_file`) and every reader
(:mod:`config.local_env`, :mod:`config.grafana_cloud`) share one parser without
an import cycle — ``env_file`` already imports ``local_env.get_project_env_path``.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

# Optional ``export `` prefix is how many shell-sourced env files spell assignments.
# The prefix must be a whole word (``export KEY=``), not a key that merely starts
# with those letters (``exportable=1``).
_ENV_ASSIGNMENT = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=")
# Outside quotes, `#` starts an inline comment only when preceded by whitespace,
# preserving URL fragments (`https://host/#frag`), `#alerts`, and `abc#123`.
_INLINE_COMMENT_RE = re.compile(r"\s#")


def env_assignment_key(line: str) -> str | None:
    """Return the env key a ``.env`` line assigns, or ``None`` for non-assignments."""
    match = _ENV_ASSIGNMENT.match(line)
    return match.group(1) if match else None


def _parse_quoted_value(value: str) -> str | None:
    """Extract a quoted value with optional trailing ``#`` comment, or ``None``."""
    quote = value[0]
    if quote == "'":
        end = value.find("'", 1)
        if end == -1:
            return None
        trailing = value[end + 1 :].lstrip()
        if not trailing or trailing.startswith("#"):
            return value[1:end]
        return None

    chars: list[str] = []
    idx = 1
    while idx < len(value):
        char = value[idx]
        if char == "\\":
            if idx + 1 >= len(value):
                return None
            nxt = value[idx + 1]
            # Unescape only `\"` and `\\` so unescaped Windows paths keep `\U`, `\f`, etc.
            if nxt in ('"', "\\"):
                chars.append(nxt)
            else:
                chars.append("\\")
                chars.append(nxt)
            idx += 2
            continue
        if char == '"':
            trailing = value[idx + 1 :].lstrip()
            if not trailing or trailing.startswith("#"):
                return "".join(chars)
            return None
        chars.append(char)
        idx += 1
    return None


def parse_env_value(raw_value: str) -> str:
    """Strip inline ``#`` comments and surrounding quotes from an assignment RHS."""
    stripped = raw_value.strip()
    if not stripped:
        return ""
    if stripped[0] in ('"', "'"):
        parsed = _parse_quoted_value(stripped)
        if parsed is not None:
            return parsed
    # Search raw_value before stripping leading whitespace so `KEY= # note`
    # clears to `""` while `KEY=#alerts` keeps `#`.
    match = _INLINE_COMMENT_RE.search(raw_value)
    unquoted = raw_value[: match.start()] if match else raw_value
    return unquoted.strip()


def format_env_value(value: str) -> str:
    """Quote ``value`` when unquoted serialization would alter it on reload."""
    if not value:
        return ""
    needs_quotes = (
        value[0].isspace()
        or value[-1].isspace()
        or value[0] in ('"', "'")
        or _INLINE_COMMENT_RE.search(value) is not None
    )
    if not needs_quotes:
        return value
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def load_env_file(path: Path, *, override: bool = False) -> None:
    """Export each assignment in ``path`` to ``os.environ``; a missing file is a no-op.

    Blank lines, ``#`` / ``;`` comment lines, and inline ``#`` comments are
    stripped, along with surrounding quotes. A key already in the environment is
    kept unless ``override``.
    """
    if not path.exists():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith(("#", ";")):
            continue
        key = env_assignment_key(line)
        if not key:
            continue
        value = parse_env_value(line.split("=", 1)[1])
        if override or key not in os.environ:
            os.environ[key] = value


__all__ = ["env_assignment_key", "format_env_value", "load_env_file", "parse_env_value"]
