"""Tests for ``env_overrides`` helpers shared by CLI LLM adapters."""

from __future__ import annotations

import os
from unittest.mock import patch

from integrations.llm_cli import env_overrides


def test_nonempty_env_values_skips_empty_and_missing() -> None:
    with patch.dict(
        os.environ,
        {"FOO_API_KEY": "  sk-secret  ", "BAR_API_KEY": "", "OTHER": "x"},
        clear=False,
    ):
        got = env_overrides.nonempty_env_values(("FOO_API_KEY", "BAR_API_KEY", "MISSING"))
    assert got == {"FOO_API_KEY": "sk-secret"}


def test_http_llm_provider_keys_include_openai_platform_subset() -> None:
    """Codex subset must remain embedded in multi-provider OpenCode forwarding list."""
    for key in env_overrides.OPENAI_PLATFORM_ENV_KEYS:
        assert key in env_overrides.HTTP_LLM_PROVIDER_ENV_KEYS


def test_openai_platform_keys_stable_tuple() -> None:
    assert env_overrides.OPENAI_PLATFORM_ENV_KEYS[:4] == (
        "OPENAI_API_KEY",
        "OPENAI_ORG_ID",
        "OPENAI_PROJECT_ID",
        "OPENAI_BASE_URL",
    )


def test_http_llm_provider_keys_include_deepseek_api_key() -> None:
    assert "DEEPSEEK_API_KEY" in env_overrides.HTTP_LLM_PROVIDER_ENV_KEYS


def test_each_cli_subprocess_gets_only_its_own_vendor_variables() -> None:
    """A vendor's prefixed credentials reach that vendor's CLI and no other."""
    from integrations.llm_cli.claude_code import _anthropic_env_overrides
    from integrations.llm_cli.gemini_cli import _gemini_auth_env_overrides
    from integrations.llm_cli.subprocess_env import build_cli_subprocess_env

    names = ("GEMINI_API_KEY", "CURSOR_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "KIMI_API_KEY")
    vendor_env = {name: f"value-of-{name.lower()}" for name in names}
    with patch.dict(os.environ, vendor_env, clear=False):
        shared = build_cli_subprocess_env(None)
        claude = build_cli_subprocess_env(_anthropic_env_overrides())
        gemini = build_cli_subprocess_env(_gemini_auth_env_overrides())

    assert not set(names) & shared.keys()
    assert set(names) & claude.keys() == {"CLAUDE_CODE_OAUTH_TOKEN"}
    assert set(names) & gemini.keys() == {"GEMINI_API_KEY"}
