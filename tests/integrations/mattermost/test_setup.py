"""Tests for the Mattermost setup spec and persistence tiers."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

import integrations.setup_flow as setup_flow
from integrations.mattermost.setup import MATTERMOST_SETUP

_ENV_PATH = Path("/tmp/opensre-test/.env")


@pytest.fixture
def writes(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Capture every persistence call, leaving the verifier real."""
    captured: dict[str, Any] = {"store": [], "keyring": [], "env": []}
    monkeypatch.setattr(
        setup_flow,
        "upsert_integration",
        lambda _service, payload: captured["store"].append(payload),
    )
    monkeypatch.setattr(
        setup_flow, "sync_env_secret", lambda key, value: captured["keyring"].append((key, value))
    )
    monkeypatch.setattr(
        setup_flow,
        "sync_env_values",
        lambda values, **_kw: captured["env"].append(dict(values)) or _ENV_PATH,
    )
    return captured


@pytest.fixture
def verified(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pass verification, for the cases about persistence rather than the rule."""
    monkeypatch.setattr(
        setup_flow, "_verify", lambda _spec, _creds: (True, "Mattermost connected.")
    )


@pytest.mark.usefixtures("verified")
def test_webhook_only_setup_is_accepted_and_stays_store_only(writes: dict[str, Any]) -> None:
    outcome = setup_flow.apply_setup(MATTERMOST_SETUP, {"webhook_url": "https://chat/hooks/abc"})

    assert outcome.ok is True
    assert writes["store"][0]["credentials"]["webhook_url"] == "https://chat/hooks/abc"
    assert writes["keyring"] == [("MATTERMOST_AUTH_TOKEN", "")]
    assert writes["env"] == [{"MATTERMOST_SERVER_URL": "", "MATTERMOST_DEFAULT_CHANNEL": ""}]


@pytest.mark.usefixtures("verified")
def test_token_setup_persists_to_store_keyring_and_env(writes: dict[str, Any]) -> None:
    outcome = setup_flow.apply_setup(
        MATTERMOST_SETUP,
        {
            "server_url": "https://chat.example.com",
            "auth_token": "tok",
            "default_channel": "chan-incidents",
        },
    )

    assert outcome.ok is True
    assert writes["keyring"] == [("MATTERMOST_AUTH_TOKEN", "tok")]
    env = writes["env"][0]
    assert env["MATTERMOST_SERVER_URL"] == "https://chat.example.com"
    assert env["MATTERMOST_DEFAULT_CHANNEL"] == "chan-incidents"


def test_neither_path_is_rejected_before_any_write(writes: dict[str, Any]) -> None:
    outcome = setup_flow.apply_setup(MATTERMOST_SETUP, {"default_channel": "chan-ops"})

    assert outcome.ok is False
    assert writes == {"store": [], "keyring": [], "env": []}


def test_incomplete_token_without_webhook_is_rejected(writes: dict[str, Any]) -> None:
    outcome = setup_flow.apply_setup(
        MATTERMOST_SETUP,
        {"server_url": "https://chat.example.com"},
    )

    assert outcome.ok is False
    assert "auth_token" in outcome.detail
    assert writes["store"] == []
