from __future__ import annotations

import os
from pathlib import Path

import pytest

from config.env_assignment import (
    env_assignment_key,
    format_env_value,
    load_env_file,
    parse_env_value,
)
from config.env_file import sync_env_values


def test_env_assignment_key_reads_plain_assignments() -> None:
    assert env_assignment_key("FOO=bar\n") == "FOO"
    assert env_assignment_key("  GITLAB_BASE_URL = https://example\n") == "GITLAB_BASE_URL"


def test_env_assignment_key_reads_export_prefixed_assignments() -> None:
    """Shell-sourced env files write ``export KEY=value``; that is still an assignment."""
    assert env_assignment_key("export TELEGRAM_BOT_TOKEN=secret\n") == "TELEGRAM_BOT_TOKEN"
    assert env_assignment_key("export  DD_SITE=datadoghq.com\n") == "DD_SITE"


def test_env_assignment_key_does_not_treat_exportable_as_a_prefix() -> None:
    assert env_assignment_key("exportable=1\n") == "exportable"


def test_env_assignment_key_ignores_comments_and_blank_lines() -> None:
    assert env_assignment_key("# FOO=bar\n") is None
    assert env_assignment_key("\n") is None
    assert env_assignment_key("just text\n") is None


@pytest.mark.parametrize(
    ("raw_rhs", "expected"),
    [
        ("", ""),
        ("   ", ""),
        ("            # e.g. http://localhost:4000/v1", ""),
        (" # inline note on blank value", ""),
        ("value # inline comment", "value"),
        ("value\t# tab inline comment", "value"),
        ("https://example.com/path#fragment", "https://example.com/path#fragment"),
        ("abc#123", "abc#123"),
        ("#alerts", "#alerts"),
        ("foo#bar # trailing comment", "foo#bar"),
        ("a;b # semicolon inside value", "a;b"),
        ('"value # keep" # comment', "value # keep"),
        ("'value # keep' # comment", "value # keep"),
        ('"value"#comment', "value"),
        ('"" # empty double-quoted', ""),
        ("'' # empty single-quoted", ""),
        (r'"say \"hello\" # keep" # comment', 'say "hello" # keep'),
        (r'"C:\\Users\\alice\\Cluster #2\\config"', r"C:\Users\alice\Cluster #2\config"),
        (r'"C:\Users\alice\Cluster #2\config"', r"C:\Users\alice\Cluster #2\config"),
        ("\"'inner'\"", "'inner'"),
        ("'\"inner\"'", '"inner"'),
        ('"unterminated # comment', '"unterminated'),
        ('"foo" trailing # comment', '"foo" trailing'),
    ],
)
def test_parse_env_value_handles_comments_quotes_and_hashes(raw_rhs: str, expected: str) -> None:
    assert parse_env_value(raw_rhs) == expected


def test_load_env_file_strips_inline_comments_and_respects_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_path = tmp_path / ".env"
    env_path.write_text(
        "# full-line comment\n"
        "; semicolon comment\n"
        "BLANK_WITH_NOTE=            # e.g. http://localhost:4000/v1\n"
        "PLAIN=hello # inline note\n"
        "export EXPORTED_VAL=world # export note\n"
        "FRAGMENT=https://example.com/docs#section # trailing\n"
        'QUOTED="a # b" # comment\n'
        "EXISTING=from-file # should not clobber without override\n",
        encoding="utf-8",
    )
    for key in ("BLANK_WITH_NOTE", "PLAIN", "EXPORTED_VAL", "FRAGMENT", "QUOTED"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("EXISTING", "from-process")

    load_env_file(env_path, override=False)

    assert os.environ["BLANK_WITH_NOTE"] == ""
    assert os.environ["PLAIN"] == "hello"
    assert os.environ["EXPORTED_VAL"] == "world"
    assert os.environ["FRAGMENT"] == "https://example.com/docs#section"
    assert os.environ["QUOTED"] == "a # b"
    assert os.environ["EXISTING"] == "from-process"

    load_env_file(env_path, override=True)
    assert os.environ["EXISTING"] == "from-file"


@pytest.mark.parametrize(
    "value",
    [
        "",
        "plain-value",
        "ODBC Driver 18 for SQL Server",
        "https://example.com/path#fragment",
        "#alerts",
        "/home/me/Cluster #2/config",
        r"C:\Users\me\Cluster #2\config",
        "  leading and trailing  ",
        '"quoted" # and hash',
        "'single' # and hash",
        "tab\t#comment",
    ],
)
def test_sync_env_values_and_load_env_file_round_trip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    """Values written by ``sync_env_values`` reload verbatim through ``load_env_file``."""
    env_path = tmp_path / ".env"
    monkeypatch.delenv("ROUNDTRIP_KEY", raising=False)

    sync_env_values({"ROUNDTRIP_KEY": value}, env_path=env_path)
    load_env_file(env_path, override=True)

    assert os.environ["ROUNDTRIP_KEY"] == value
    assert parse_env_value(format_env_value(value)) == value
