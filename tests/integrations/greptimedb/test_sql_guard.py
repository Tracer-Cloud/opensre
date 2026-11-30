"""The read-only SQL guard: what passes, what is refused, and how results are bounded."""

from __future__ import annotations

import pytest

from integrations.greptimedb.sql_guard import (
    bound_statement,
    guard_statement,
    is_wrappable,
    refusal_message,
    strip_comments,
    writing_sql_keyword,
)


@pytest.mark.parametrize(
    "statement",
    [
        "SELECT * FROM logs",
        "select count(*) from public.metrics where time > now() - interval '1 hour'",
        "WITH x AS (SELECT 1) SELECT * FROM x LIMIT 5",
        "SHOW TABLES FROM public",
        "DESCRIBE public.logs",
        "EXPLAIN SELECT * FROM logs",
    ],
)
def test_reads_pass(statement: str) -> None:
    assert writing_sql_keyword(statement) is None


@pytest.mark.parametrize(
    ("statement", "refused"),
    [
        ("INSERT INTO logs VALUES (1)", "INSERT"),
        ("UPDATE logs SET message = 'x'", "UPDATE"),
        ("DELETE FROM logs", "DELETE"),
        ("CREATE TABLE t (a int)", "CREATE"),
        ("DROP TABLE logs", "DROP"),
        ("TRUNCATE TABLE logs", "TRUNCATE"),
        ("COPY logs TO '/tmp/x.csv'", "COPY"),
        ("CALL admin_fn()", "CALL"),
        ("ADMIN flush()", "ADMIN"),
        ("SELECT * FROM logs; DROP TABLE logs", ";"),
        ("SELECT * INTO new_table FROM logs", "INTO"),
        ("SELECT 1 AS x -- DELETE FROM logs\nFROM t", None),
        ("SELECT /* UPDATE */ * FROM logs", None),
        ("SELECT 'DELETE FROM logs' AS message", None),
        ('SELECT "DROP" FROM logs', None),
        ("SELECT * FROM logs WHERE message = 'it''s; fine'", None),
        ("WITH d AS (DELETE FROM logs RETURNING *) SELECT * FROM d", "DELETE"),
        ("", "empty statement"),
        ("   ", "empty statement"),
    ],
)
def test_writes_and_disguised_writes_are_refused(statement: str, refused: str | None) -> None:
    assert writing_sql_keyword(statement) == refused


def test_strip_comments_leaves_quoted_text_alone() -> None:
    assert (
        strip_comments("SELECT '-- not a comment' AS a -- real comment\n")
        == "SELECT '-- not a comment' AS a  \n"
    )
    assert strip_comments("SELECT /* a */ 1 /* b */") == "SELECT   1  "


def test_bound_statement_wraps_every_select_regardless_of_its_own_limit() -> None:
    # The statement's LIMIT is never trusted to be within the configured ceiling,
    # and the wrapper asks for one lookahead row (LIMIT n + 1) so truncation is exact.
    assert (
        bound_statement("SELECT * FROM t", 50)
        == "SELECT * FROM (SELECT * FROM t) AS bounded LIMIT 51"
    )
    assert bound_statement("SELECT * FROM t LIMIT 5000", 50) == (
        "SELECT * FROM (SELECT * FROM t LIMIT 5000) AS bounded LIMIT 51"
    )
    assert bound_statement("SELECT * FROM t LIMIT 5", 50) == (
        "SELECT * FROM (SELECT * FROM t LIMIT 5) AS bounded LIMIT 51"
    )
    assert bound_statement("SELECT * FROM (SELECT * FROM t LIMIT 10) x -- LIMIT 1", 7) == (
        "SELECT * FROM (SELECT * FROM (SELECT * FROM t LIMIT 10) x) AS bounded LIMIT 8"
    )
    # Non-query statements cannot be wrapped; the caller caps their rows instead.
    assert bound_statement("SHOW TABLES", 50) == "SHOW TABLES"
    assert bound_statement("DESCRIBE t", 50) == "DESCRIBE t"
    assert bound_statement("WITH a AS (SELECT 1) SELECT * FROM a", 7) == (
        "SELECT * FROM (WITH a AS (SELECT 1) SELECT * FROM a) AS bounded LIMIT 8"
    )


def test_guard_statement_pairs_the_bounded_statement_with_a_refusal() -> None:
    statement, refused = guard_statement("SELECT * FROM t", 10)
    assert refused is None and statement.endswith("LIMIT 11")
    statement, refused = guard_statement("DELETE FROM t", 10)
    assert statement == "" and refused == "DELETE"
    assert "writes or changes data" in refusal_message("DELETE")


def test_is_wrappable_distinguishes_queries_from_show_and_describe() -> None:
    assert is_wrappable("SELECT 1") and is_wrappable("with x as (select 1) select * from x")
    assert is_wrappable("-- comment\nSELECT 1")
    assert (
        not is_wrappable("SHOW TABLES")
        and not is_wrappable("DESCRIBE t")
        and not is_wrappable("EXPLAIN SELECT 1")
    )
