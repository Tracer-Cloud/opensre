"""Tests for integrations.mattermost.alarms.MattermostAlarmDispatcher."""

from __future__ import annotations

from typing import Any

import pytest

from integrations.mattermost.alarms import MattermostAlarmDispatcher
from integrations.mattermost.credentials import MattermostCredentials

_TOKEN_CREDS = MattermostCredentials(
    server_url="https://chat.example.com",
    auth_token="tok",
    channel="chan-incidents",
)
_WEBHOOK_CREDS = MattermostCredentials(webhook_url="https://chat.example.com/hooks/abc")


def _patch_clock(monkeypatch: pytest.MonkeyPatch, ticks: list[float]) -> None:
    iterator = iter(ticks)
    monkeypatch.setattr(MattermostAlarmDispatcher, "_now", staticmethod(lambda: next(iterator)))


def test_first_dispatch_calls_token_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []

    def _fake_post(
        server_url: str, channel_id: str, text: str, auth_token: str
    ) -> tuple[bool, str, str]:
        calls.append(
            {
                "server_url": server_url,
                "channel_id": channel_id,
                "text": text,
                "auth_token": auth_token,
            }
        )
        return True, "", "m-1"

    monkeypatch.setattr("integrations.mattermost.alarms.post_mattermost_message", _fake_post)
    _patch_clock(monkeypatch, [100.0])

    dispatcher = MattermostAlarmDispatcher(_TOKEN_CREDS)

    assert dispatcher.dispatch("max_cpu", "CPU pegged at 95%") is True
    assert calls == [
        {
            "server_url": "https://chat.example.com",
            "channel_id": "chan-incidents",
            "text": "CPU pegged at 95%",
            "auth_token": "tok",
        }
    ]


def test_webhook_only_creds_use_webhook_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "integrations.mattermost.alarms.post_mattermost_webhook",
        lambda webhook_url, text: (
            calls.append({"webhook_url": webhook_url, "text": text}) or (True, "")
        ),  # type: ignore[func-returns-value]
    )
    _patch_clock(monkeypatch, [100.0])

    dispatcher = MattermostAlarmDispatcher(_WEBHOOK_CREDS)

    assert dispatcher.dispatch("max_cpu", "CPU pegged at 95%") is True
    assert calls[0]["webhook_url"] == "https://chat.example.com/hooks/abc"


def test_second_dispatch_within_cooldown_is_suppressed(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(
        "integrations.mattermost.alarms.post_mattermost_message",
        lambda _s, _c, text, _t: calls.append(text) or (True, "", "m-1"),  # type: ignore[func-returns-value]
    )
    _patch_clock(monkeypatch, [100.0, 200.0])

    dispatcher = MattermostAlarmDispatcher(_TOKEN_CREDS, cooldown_seconds=300.0)

    assert dispatcher.dispatch("max_cpu", "first") is True
    assert dispatcher.dispatch("max_cpu", "second") is False
    assert calls == ["first"]


def test_second_dispatch_after_cooldown_calls_transport_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(
        "integrations.mattermost.alarms.post_mattermost_message",
        lambda _s, _c, text, _t: calls.append(text) or (True, "", "m-1"),  # type: ignore[func-returns-value]
    )
    _patch_clock(monkeypatch, [100.0, 450.0])

    dispatcher = MattermostAlarmDispatcher(_TOKEN_CREDS, cooldown_seconds=300.0)

    assert dispatcher.dispatch("max_cpu", "first") is True
    assert dispatcher.dispatch("max_cpu", "second") is True
    assert calls == ["first", "second"]


def test_failed_delivery_keeps_cooldown_armed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "integrations.mattermost.alarms.post_mattermost_message",
        lambda *_a, **_kw: (False, "upstream 500", ""),
    )
    _patch_clock(monkeypatch, [100.0, 120.0])

    dispatcher = MattermostAlarmDispatcher(_TOKEN_CREDS, cooldown_seconds=300.0)

    assert dispatcher.dispatch("max_cpu", "first") is False
    assert dispatcher.dispatch("max_cpu", "second") is False
