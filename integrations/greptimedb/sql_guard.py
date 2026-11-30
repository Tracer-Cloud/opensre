"""Read-only guard for model-written SQL sent to GreptimeDB.

The same contract as the Splunk search guard in ``integrations/splunk/client.py``:
the statement is written by the model, which reads untrusted log and alert text,
and runs with the stored credential — so anything that writes, deletes, sends
data out, or runs code is refused **before** a request is made. Comments are
stripped first so a keyword cannot hide behind one, and a statement may not
carry a second statement after a ``;``.
"""

from __future__ import annotations

import re

#: First keywords of a statement that can only read.
READ_ONLY_OPENERS: tuple[str, ...] = ("SELECT", "WITH", "SHOW", "DESCRIBE", "DESC", "EXPLAIN")
#: Keywords refused wherever they appear at statement level. ``INTO`` catches
#: ``SELECT … INTO new_table``; ``COPY``/``CALL``/``ADMIN`` cover GreptimeDB's
#: bulk and administrative statements.
REFUSED_KEYWORDS: tuple[str, ...] = (
    "INSERT",
    "UPDATE",
    "DELETE",
    "MERGE",
    "UPSERT",
    "INTO",
    "DROP",
    "CREATE",
    "ALTER",
    "TRUNCATE",
    "RENAME",
    "COPY",
    "CALL",
    "EXEC",
    "EXECUTE",
    "GRANT",
    "REVOKE",
    "SET",
    "ATTACH",
    "DETACH",
    "KILL",
    "CANCEL",
    "ADMIN",
    "OPTIMIZE",
    "VACUUM",
    "REFRESH",
    "LOAD",
    "IMPORT",
    "EXPORT",
)

_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

# Segment kinds yielded by :func:`segments`.
_TEXT, _STRING, _IDENTIFIER, _COMMENT = "text", "string", "identifier", "comment"


def segments(statement: str) -> list[tuple[str, str]]:
    """Split a statement into ``(kind, text)`` pieces: code, 'string', "identifier", comment.

    One left-to-right scan tracks ``'…'`` strings (``''`` escapes), ``"…"``
    identifiers, ``-- …`` line comments, and ``/* … */`` block comments, so a
    comment inside a string stays a string and a keyword inside a comment or a
    literal is never mistaken for syntax.
    """
    out: list[tuple[str, str]] = []
    i, n = 0, len(statement)
    while i < n:
        ch = statement[i]
        nxt = statement[i + 1] if i + 1 < n else ""
        if ch == "-" and nxt == "-":
            end = statement.find("\n", i)
            end = n if end == -1 else end
            out.append((_COMMENT, statement[i:end]))
            i = end
            continue
        if ch == "/" and nxt == "*":
            end = statement.find("*/", i + 2)
            end = n if end == -1 else end + 2
            out.append((_COMMENT, statement[i:end]))
            i = end
            continue
        if ch == "'":
            j = i + 1
            while j < n:
                if statement[j] == "'":
                    if j + 1 < n and statement[j + 1] == "'":
                        j += 2
                        continue
                    break
                j += 1
            out.append((_STRING, statement[i : j + 1]))
            i = j + 1
            continue
        if ch == '"':
            j = statement.find('"', i + 1)
            j = n - 1 if j == -1 else j
            out.append((_IDENTIFIER, statement[i : j + 1]))
            i = j + 1
            continue
        out.append((_TEXT, ch))
        i += 1
    return out


def scan(statement: str) -> str:
    """The statement with comments removed and literals blanked, for keyword analysis."""
    return "".join(
        " "
        if kind == _COMMENT
        else "''"
        if kind == _STRING
        else '""'
        if kind == _IDENTIFIER
        else text
        for kind, text in segments(statement)
    )


def strip_comments(statement: str) -> str:
    """Drop ``-- …`` and ``/* … */`` comments; strings and identifiers are kept verbatim."""
    return "".join(" " if kind == _COMMENT else text for kind, text in segments(statement))


def _tokens(statement: str) -> list[tuple[str, int]]:
    """Words with the parenthesis depth at which they appear, literals masked."""
    masked = scan(statement)
    tokens: list[tuple[str, int]] = []
    for match in _WORD.finditer(masked):
        depth = masked.count("(", 0, match.start()) - masked.count(")", 0, match.start())
        tokens.append((match.group(0).upper(), depth))
    return tokens


def writing_sql_keyword(statement: str) -> str | None:
    """The first keyword that makes *statement* something other than a read, or ``None``.

    A statement passes when its first keyword is a read opener, it contains no
    refused keyword at any depth, and it carries no statement separator.
    """
    text = statement.strip()
    if not text:
        return "empty statement"
    masked = scan(text)
    if ";" in masked:
        return ";"
    tokens = _tokens(text)
    if not tokens:
        return "empty statement"
    first, _ = tokens[0]
    if first not in READ_ONLY_OPENERS:
        return first
    for word, _ in tokens[1:]:
        if word in REFUSED_KEYWORDS:
            return word
    return None


def bound_statement(statement: str, limit: int) -> str:
    """Wrap a ``SELECT``/``WITH`` so the server returns at most *limit* + 1 rows.

    The statement's own ``LIMIT`` is not trusted to be small enough (it may exceed
    the configured ceiling, or be absent), so every read query is wrapped in a
    derived table capped one row above the limit: that lookahead row lets the
    caller report truncation exactly instead of guessing when the cap is reached.
    ``SHOW``/``DESCRIBE``/``EXPLAIN`` are not wrappable and are capped on the
    returned rows by the caller instead.
    """
    text = strip_comments(statement).strip()
    if not is_wrappable(text):
        return text
    return f"SELECT * FROM ({text}) AS bounded LIMIT {max(int(limit), 1) + 1}"


def is_wrappable(statement: str) -> bool:
    """Whether ``SELECT * FROM (…)`` can bound this statement (only ``SELECT``/``WITH``)."""
    return scan(statement).lstrip().upper().startswith(("SELECT", "WITH"))


def guard_statement(statement: str, limit: int) -> tuple[str, str | None]:
    """``(statement_to_run, refusal)``: the bounded statement, or why it was refused."""
    refused = writing_sql_keyword(statement)
    if refused is not None:
        return "", refused
    return bound_statement(statement, limit), None


def refusal_message(keyword: str) -> str:
    return f"The SQL keyword `{keyword}` writes or changes data; only reads run here."


__all__ = [
    "READ_ONLY_OPENERS",
    "REFUSED_KEYWORDS",
    "bound_statement",
    "guard_statement",
    "is_wrappable",
    "refusal_message",
    "scan",
    "segments",
    "strip_comments",
    "writing_sql_keyword",
]
