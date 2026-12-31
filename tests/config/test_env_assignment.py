from __future__ import annotations

import os
from pathlib import Path

import pytest

from config.env_assignment import env_assignment_key, load_env_file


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


def test_load_env_file_strips_inline_comments_without_corrupting_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                "CUSTOM_OPENAI_BASE_URL=            # e.g. http://localhost:4000/v1",
                "CUSTOM_OPENAI_MODEL=               # e.g. gpt-5.4",
                "HASH_ONLY=# comment",
                "PLAIN_KEY=value # trailing comment",
                "URL_WITH_FRAGMENT=https://example.com/docs#section # note",
                "LITERAL_HASH=abc#123",
                'QUOTED_HASH="keep # hash" # trailing comment',
                "SINGLE_QUOTED_HASH='keep # hash' # trailing comment",
                'ESCAPED_QUOTE="say \\"hi\\" # keep" # trailing comment',
                "SINGLE_QUOTED_BACKSLASH='path\\' # trailing comment",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    keys = (
        "CUSTOM_OPENAI_BASE_URL",
        "CUSTOM_OPENAI_MODEL",
        "HASH_ONLY",
        "PLAIN_KEY",
        "URL_WITH_FRAGMENT",
        "LITERAL_HASH",
        "QUOTED_HASH",
        "SINGLE_QUOTED_HASH",
        "ESCAPED_QUOTE",
        "SINGLE_QUOTED_BACKSLASH",
    )
    for key in keys:
        monkeypatch.delenv(key, raising=False)

    load_env_file(env_file)

    assert os.environ["CUSTOM_OPENAI_BASE_URL"] == ""
    assert os.environ["CUSTOM_OPENAI_MODEL"] == ""
    assert os.environ["HASH_ONLY"] == ""
    assert os.environ["PLAIN_KEY"] == "value"
    assert os.environ["URL_WITH_FRAGMENT"] == "https://example.com/docs#section"
    assert os.environ["LITERAL_HASH"] == "abc#123"
    assert os.environ["QUOTED_HASH"] == "keep # hash"
    assert os.environ["SINGLE_QUOTED_HASH"] == "keep # hash"
    assert os.environ["ESCAPED_QUOTE"] == 'say \\"hi\\" # keep'
    assert os.environ["SINGLE_QUOTED_BACKSLASH"] == "path\\"
