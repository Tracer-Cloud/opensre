"""Tests for Mattermost credential resolution."""

from __future__ import annotations

import pytest

from infrastructure.errors import OpenSREError
from infrastructure.scheduling.scheduler.credentials import resolve_mattermost_credentials
from integrations.mattermost.credentials import (
    MattermostCredentials,
    load_credentials_from_env,
)

_MATTERMOST_ENV_VARS = (
    "MATTERMOST_SERVER_URL",
    "MATTERMOST_AUTH_TOKEN",
    "MATTERMOST_WEBHOOK_URL",
    "MATTERMOST_DEFAULT_CHANNEL",
)


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for env_var in _MATTERMOST_ENV_VARS:
        monkeypatch.delenv(env_var, raising=False)
    monkeypatch.setattr(
        "infrastructure.scheduling.scheduler.credentials._get_integration_credential",
        lambda *_: "",
    )
    monkeypatch.setattr(
        "integrations.catalog.resolve_effective_integrations",
        lambda: {},
    )


def test_credentials_repr_does_not_leak_secrets() -> None:
    creds = MattermostCredentials(
        server_url="https://chat.example.com",
        auth_token="super-secret-token",
        webhook_url="https://chat.example.com/hooks/super-secret-hook",
        channel="chan-incidents",
    )
    rendered = repr(creds)
    assert "super-secret-token" not in rendered
    assert "super-secret-hook" not in rendered
    assert "chan-incidents" in rendered


def test_resolve_mattermost_credentials_prefers_task_params_over_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MATTERMOST_SERVER_URL", "https://env.example.com")
    monkeypatch.setenv("MATTERMOST_AUTH_TOKEN", "env-token")
    creds = resolve_mattermost_credentials(
        {"server_url": "https://params.example.com", "auth_token": "param-token"}
    )
    assert creds["server_url"] == "https://params.example.com"
    assert creds["auth_token"] == "param-token"


def test_token_mode_with_channel_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MATTERMOST_SERVER_URL", "https://chat.example.com")
    monkeypatch.setenv("MATTERMOST_AUTH_TOKEN", "tok")

    creds = load_credentials_from_env(channel_override="chan-ops")

    assert creds.has_token is True
    assert creds.channel == "chan-ops"


def test_token_mode_falls_back_to_default_channel(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MATTERMOST_SERVER_URL", "https://chat.example.com")
    monkeypatch.setenv("MATTERMOST_AUTH_TOKEN", "tok")
    monkeypatch.setenv("MATTERMOST_DEFAULT_CHANNEL", "chan-incidents")

    creds = load_credentials_from_env()

    assert creds.channel == "chan-incidents"


def test_token_mode_without_any_channel_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MATTERMOST_SERVER_URL", "https://chat.example.com")
    monkeypatch.setenv("MATTERMOST_AUTH_TOKEN", "tok")

    with pytest.raises(OpenSREError) as exc_info:
        load_credentials_from_env()
    assert "channel" in str(exc_info.value).lower()


def test_webhook_only_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MATTERMOST_WEBHOOK_URL", "https://chat.example.com/hooks/abc")

    creds = load_credentials_from_env()

    assert creds.has_token is False
    assert creds.webhook_url == "https://chat.example.com/hooks/abc"


def test_webhook_only_rejects_explicit_channel(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MATTERMOST_WEBHOOK_URL", "https://chat.example.com/hooks/abc")

    with pytest.raises(OpenSREError) as exc_info:
        load_credentials_from_env(channel_override="chan-ops")
    assert "token credentials" in str(exc_info.value).lower()


def test_token_mode_preferred_over_webhook_when_both_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MATTERMOST_SERVER_URL", "https://chat.example.com")
    monkeypatch.setenv("MATTERMOST_AUTH_TOKEN", "tok")
    monkeypatch.setenv("MATTERMOST_WEBHOOK_URL", "https://chat.example.com/hooks/abc")
    monkeypatch.setenv("MATTERMOST_DEFAULT_CHANNEL", "chan-incidents")

    creds = load_credentials_from_env()

    assert creds.has_token is True
    assert creds.channel == "chan-incidents"


def test_unconfigured_raises() -> None:
    with pytest.raises(OpenSREError) as exc_info:
        load_credentials_from_env()
    assert "not configured" in str(exc_info.value).lower()
