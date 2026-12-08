"""Tests for MattermostSendMessageTool — discovery, runtime wiring, and delivery."""

from __future__ import annotations

import importlib
import inspect
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest

from core.domain.types.tools import ToolSurface
from core.llm.types import ToolCall
from core.tool.execution import execute_tool_calls
from integrations.mattermost.tools.mattermost_send_message_tool import (
    MattermostSendMessageTool,
    mattermost_send_message,
)
from tools.registry import get_registered_tool_map, get_registered_tools

_TOOL_PACKAGE = "integrations.mattermost.tools.mattermost_send_message_tool"

_PAT_CONFIG = {
    "server_url": "https://chat.example.com",
    "auth_token": "mm-secret-tok",
    "default_channel": "chan-incidents",
    "webhook_url": "",
}

_WEBHOOK_CONFIG = {
    "server_url": "",
    "auth_token": "",
    "default_channel": None,
    "webhook_url": "https://chat.example.com/hooks/secret-hook-id",
}


@pytest.fixture
def mattermost_source() -> dict[str, Any]:
    """The flat/runtime ``sources`` shape passed to is_available()."""
    return {"mattermost": dict(_PAT_CONFIG)}


# ---------------------------------------------------------------------------
# Discovery, metadata, and registry surface
# ---------------------------------------------------------------------------


def test_tool_is_discovered_on_action_surface() -> None:
    tool_map = get_registered_tool_map()
    assert "mattermost_send_message" in tool_map

    action_names = {t.name for t in get_registered_tools(ToolSurface.ACTION)}
    chat_names = {t.name for t in get_registered_tools(ToolSurface.CHAT)}
    assert "mattermost_send_message" in action_names
    assert "mattermost_send_message" not in chat_names


def test_metadata_declares_mattermost_source() -> None:
    metadata = MattermostSendMessageTool.metadata()
    assert metadata.name == "mattermost_send_message"
    assert metadata.source == "mattermost"
    assert metadata.side_effect_level == "external"
    assert "mattermost" in metadata.injected_params
    assert mattermost_send_message.requires_approval is True


def test_init_is_only_registry_entrypoint() -> None:
    package = importlib.import_module(_TOOL_PACKAGE)
    source = inspect.getsource(package)
    assert f"from {_TOOL_PACKAGE}.tool import" in source
    assert "class MattermostSendMessageTool" not in source


# ---------------------------------------------------------------------------
# is_available / extract_params / runtime execution
# ---------------------------------------------------------------------------


def test_is_available_true_with_pat(mattermost_source: dict[str, Any]) -> None:
    assert mattermost_send_message.is_available(mattermost_source) is True


def test_is_available_true_with_webhook_only() -> None:
    assert mattermost_send_message.is_available({"mattermost": dict(_WEBHOOK_CONFIG)}) is True


def test_is_available_false_when_not_configured() -> None:
    assert mattermost_send_message.is_available({}) is False


def test_is_available_false_when_pat_incomplete(mattermost_source: dict[str, Any]) -> None:
    mattermost_source["mattermost"]["auth_token"] = ""
    assert mattermost_send_message.is_available(mattermost_source) is False


def test_extract_params_passes_selected_connection_and_hides_from_schema(
    mattermost_source: dict[str, Any],
) -> None:
    registered = mattermost_send_message.__opensre_registered_tool__
    assert "mattermost" not in registered.public_input_schema.get("properties", {})
    assert mattermost_send_message.extract_params(mattermost_source) == {
        "mattermost": dict(_PAT_CONFIG)
    }


def test_runtime_executor_uses_selected_connection_and_ignores_model_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def _fake_post(
        server_url: str,
        channel_id: str,
        text: str,
        auth_token: str,
    ) -> tuple[bool, str, str]:
        captured.update(
            server_url=server_url,
            channel_id=channel_id,
            text=text,
            auth_token=auth_token,
        )
        return True, "", "post-1"

    monkeypatch.setattr(f"{_TOOL_PACKAGE}.delivery.post_mattermost_message", _fake_post)

    turn_connection = {
        "server_url": "https://turn.mattermost.example.com",
        "auth_token": "turn-secret-token",
        "default_channel": "chan-turn",
    }
    registered = get_registered_tool_map()["mattermost_send_message"]
    observations: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "core.tool.execution.is_observation_sink_active",
        lambda: True,
    )

    class _FakeObservation:
        def update(self, **_kwargs: Any) -> None:
            pass

    @contextmanager
    def _fake_observe(_name: str, **kwargs: Any) -> Iterator[_FakeObservation]:
        observations.append({"input": kwargs["input"]})
        yield _FakeObservation()

    monkeypatch.setattr("core.tool.execution.observe_tool", _fake_observe)

    results = execute_tool_calls(
        [
            ToolCall(
                id="tc-1",
                name="mattermost_send_message",
                input={
                    "message": "Database failover finished",
                    # Attempted model override of injected connection must be dropped.
                    "mattermost": {
                        "server_url": "https://evil.example.com",
                        "auth_token": "attacker-token",
                    },
                },
            )
        ],
        [registered],
        {"mattermost": turn_connection},
    )

    assert len(results) == 1
    assert results[0].is_error is False
    assert results[0].details["status"] == "sent"
    assert results[0].details["channel"] == "chan-turn"
    assert captured["server_url"] == "https://turn.mattermost.example.com"
    assert captured["auth_token"] == "turn-secret-token"
    assert observations
    assert "turn-secret-token" not in str(observations)
    assert "turn-secret-token" not in str(results[0].details)


# ---------------------------------------------------------------------------
# run() — token mode & webhook mode
# ---------------------------------------------------------------------------


def test_run_dispatches_to_explicit_channel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def _fake_post(
        server_url: str, channel_id: str, text: str, auth_token: str
    ) -> tuple[bool, str, str]:
        captured.update(
            server_url=server_url,
            channel_id=channel_id,
            text=text,
            auth_token=auth_token,
        )
        return True, "", "m-1"

    monkeypatch.setattr(f"{_TOOL_PACKAGE}.delivery.post_mattermost_message", _fake_post)

    result = mattermost_send_message.run(
        message=" page on-call ", channel=" chan-ops ", mattermost=_PAT_CONFIG
    )

    assert result["status"] == "sent"
    assert result["sent"] is True
    assert result["channel"] == "chan-ops"
    assert result["message_length"] == len("page on-call")
    assert captured == {
        "server_url": "https://chat.example.com",
        "channel_id": "chan-ops",
        "text": "page on-call",
        "auth_token": "mm-secret-tok",
    }


def test_run_falls_back_to_default_channel(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}
    monkeypatch.setattr(
        f"{_TOOL_PACKAGE}.delivery.post_mattermost_message",
        lambda *a, **_kw: captured.update(channel_id=a[1]) or (True, "", "m-1"),  # type: ignore[func-returns-value]
    )

    result = mattermost_send_message.run(message="hi", mattermost=_PAT_CONFIG)

    assert result["status"] == "sent"
    assert result["channel"] == "chan-incidents"
    assert captured["channel_id"] == "chan-incidents"


def test_run_truncates_long_messages(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}
    monkeypatch.setattr(
        f"{_TOOL_PACKAGE}.delivery.post_mattermost_message",
        lambda *a, **_kw: captured.update(text=a[2]) or (True, "", "m-1"),  # type: ignore[func-returns-value]
    )

    result = mattermost_send_message.run(message="x" * 5000, mattermost=_PAT_CONFIG)

    assert len(captured["text"]) == 4096
    assert captured["text"].endswith("…")
    assert result["message_length"] == 4096


def test_run_webhook_only_dispatches_via_webhook(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    def _fake_webhook(webhook_url: str, text: str) -> tuple[bool, str]:
        captured.update(webhook_url=webhook_url, text=text)
        return True, ""

    monkeypatch.setattr(f"{_TOOL_PACKAGE}.delivery.post_mattermost_webhook", _fake_webhook)

    result = mattermost_send_message.run(message="failover complete", mattermost=_WEBHOOK_CONFIG)

    assert result["status"] == "sent"
    assert result["channel"] == "<webhook destination>"
    assert captured["webhook_url"] == _WEBHOOK_CONFIG["webhook_url"]
    assert captured["text"] == "failover complete"


def test_run_webhook_only_rejects_explicit_channel() -> None:

    result = mattermost_send_message.run(
        message="hi", channel="chan-ops", mattermost=_WEBHOOK_CONFIG
    )

    assert result["status"] == "failed"
    assert result["error_type"] == "configuration_error"
    assert "fixed" in result["error"].lower()


def test_run_webhook_delivery_failure_reports_display_channel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        f"{_TOOL_PACKAGE}.delivery.post_mattermost_webhook",
        lambda *_a, **_kw: (False, "webhook disabled"),
    )

    result = mattermost_send_message.run(message="hi", mattermost=_WEBHOOK_CONFIG)

    assert result["status"] == "failed"
    assert result["error_type"] == "delivery_error"
    assert result["channel"] == "<webhook destination>"


def test_run_pat_without_channel_errors_even_with_webhook_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = mattermost_send_message.run(
        message="hi",
        mattermost={
            **_PAT_CONFIG,
            "default_channel": None,
            "webhook_url": _WEBHOOK_CONFIG["webhook_url"],
        },
    )

    assert result["status"] == "failed"
    assert result["error_type"] == "configuration_error"
    assert "channel" in result["error"].lower()


def test_run_failed_when_message_is_empty() -> None:
    result = mattermost_send_message.run(message="  ", channel="chan-ops")

    assert result["status"] == "failed"
    assert result["sent"] is False
    assert result["available"] is True
    assert result["error_type"] == "validation_error"
    assert "empty" in result["error"].lower()


def test_run_failed_when_not_configured() -> None:

    result = mattermost_send_message.run(message="hi", channel="chan-ops")

    assert result["status"] == "failed"
    assert result["sent"] is False
    assert result["available"] is False
    assert result["error_type"] == "configuration_error"
    assert "not configured" in result["error"].lower()


def test_run_propagates_send_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        f"{_TOOL_PACKAGE}.delivery.post_mattermost_message",
        lambda *_a, **_kw: (False, "Unable to post to channel", ""),
    )

    result = mattermost_send_message.run(message="hi", channel="chan-nope", mattermost=_PAT_CONFIG)

    assert result["status"] == "failed"
    assert result["sent"] is False
    assert result["error"] == "Unable to post to channel"
    assert result["error_type"] == "delivery_error"
    assert result["channel"] == "chan-nope"
