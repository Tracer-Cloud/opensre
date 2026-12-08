"""Tests for Mattermost config, classify, catalog env loading, and verifier."""

from __future__ import annotations

from http import HTTPStatus
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from pydantic import ValidationError

from config.constants import (
    MATTERMOST_AUTH_TOKEN_ENV,
    MATTERMOST_DEFAULT_CHANNEL_ENV,
    MATTERMOST_SERVER_URL_ENV,
    MATTERMOST_WEBHOOK_URL_ENV,
)
from integrations.catalog import (
    load_env_integration_services,
    load_env_integrations,
    resolve_effective_integrations,
)
from integrations.config_models import MattermostConfig
from integrations.mattermost import classify
from integrations.mattermost.config import classify as config_classify
from integrations.mattermost.verifier import verify_mattermost

# ---------------------------------------------------------------------------
# Public constants & config
# ---------------------------------------------------------------------------


def test_constants_are_exported_from_config_constants() -> None:
    assert MATTERMOST_SERVER_URL_ENV == "MATTERMOST_SERVER_URL"
    assert MATTERMOST_AUTH_TOKEN_ENV == "MATTERMOST_AUTH_TOKEN"
    assert MATTERMOST_DEFAULT_CHANNEL_ENV == "MATTERMOST_DEFAULT_CHANNEL"
    assert MATTERMOST_WEBHOOK_URL_ENV == "MATTERMOST_WEBHOOK_URL"


def test_config_strips_trailing_slash_from_server_url() -> None:
    cfg = MattermostConfig.model_validate(
        {"server_url": "https://chat.example.com/", "auth_token": "tok"}
    )
    assert cfg.server_url == "https://chat.example.com"


def test_config_rejects_server_url_without_scheme() -> None:
    with pytest.raises(ValidationError):
        MattermostConfig.model_validate({"server_url": "chat.example.com", "auth_token": "tok"})


@pytest.mark.parametrize("field", ["server_url", "auth_token"])
def test_config_rejects_blank_pat_fields_without_webhook(field: str) -> None:
    payload = {"server_url": "https://chat.example.com", "auth_token": "tok"}
    payload[field] = "   "
    with pytest.raises(ValidationError):
        MattermostConfig.model_validate(payload)


def test_config_accepts_webhook_only() -> None:
    cfg = MattermostConfig.model_validate({"webhook_url": "https://chat.example.com/hooks/abc"})
    assert cfg.webhook_url == "https://chat.example.com/hooks/abc"
    assert cfg.auth_token == ""


def test_config_rejects_invalid_webhook_url() -> None:
    with pytest.raises(ValidationError):
        MattermostConfig.model_validate({"webhook_url": "chat.example.com/hooks/abc"})


def test_config_accepts_both_modes() -> None:
    cfg = MattermostConfig.model_validate(
        {
            "server_url": "https://chat.example.com",
            "auth_token": "tok",
            "webhook_url": "https://chat.example.com/hooks/abc",
        }
    )
    assert cfg.server_url and cfg.webhook_url


# ---------------------------------------------------------------------------
# classify
# ---------------------------------------------------------------------------


def test_classify_is_defined_in_config_and_reexported() -> None:
    assert classify is config_classify


def test_classify_returns_config_for_valid_credentials() -> None:
    cfg, key = classify(
        {
            "server_url": "https://chat.example.com",
            "auth_token": "tok",
            "default_channel": "chan-1",
        },
        record_id="rec-1",
    )
    assert key == "mattermost"
    assert cfg is not None
    assert cfg.server_url == "https://chat.example.com"
    assert cfg.default_channel == "chan-1"


def test_classify_skips_when_auth_missing() -> None:
    assert classify({"server_url": "https://chat.example.com"}, record_id="rec-1") == (None, None)


def test_classify_accepts_webhook_only_credentials() -> None:
    cfg, key = classify(
        {"webhook_url": "https://chat.example.com/hooks/abc"},
        record_id="rec-1",
    )
    assert key == "mattermost"
    assert cfg is not None
    assert cfg.webhook_url == "https://chat.example.com/hooks/abc"


def test_classify_validation_error_returns_none_and_reports() -> None:
    secret_value = "leaked-secret-token"

    with patch("infrastructure.observability.errors.boundary.capture_exception") as mock_report:
        result = classify(
            {"auth_token": secret_value, "server_url": "not-a-url"},
            record_id="rec-mm",
        )

    assert result == (None, None)
    assert mock_report.call_count == 1
    exc_arg = mock_report.call_args.args[0]
    assert not isinstance(exc_arg, ValidationError)
    assert str(exc_arg) == "mattermost config validation failed"
    assert secret_value not in str(exc_arg)


# ---------------------------------------------------------------------------
# Catalog environment loading
# ---------------------------------------------------------------------------


def test_env_only_pat_loads_into_catalog_and_effective_resolution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for var in (
        MATTERMOST_SERVER_URL_ENV,
        MATTERMOST_AUTH_TOKEN_ENV,
        MATTERMOST_DEFAULT_CHANNEL_ENV,
        MATTERMOST_WEBHOOK_URL_ENV,
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv(MATTERMOST_SERVER_URL_ENV, "https://chat.example.com/")
    monkeypatch.setenv(MATTERMOST_AUTH_TOKEN_ENV, "mm-env-token")
    monkeypatch.setenv(MATTERMOST_DEFAULT_CHANNEL_ENV, "chan-incidents")

    assert "mattermost" in load_env_integration_services()

    env_records = load_env_integrations()
    mm_record = next(r for r in env_records if r.get("service") == "mattermost")
    assert mm_record["credentials"]["server_url"] == "https://chat.example.com"
    assert mm_record["credentials"]["auth_token"] == "mm-env-token"
    assert mm_record["credentials"]["default_channel"] == "chan-incidents"

    effective = resolve_effective_integrations(store_integrations=[], env_integrations=env_records)
    assert effective["mattermost"]["config"]["server_url"] == "https://chat.example.com"
    assert effective["mattermost"]["config"]["auth_token"] == "mm-env-token"
    assert effective["mattermost"]["config"]["default_channel"] == "chan-incidents"


def test_env_only_webhook_loads_into_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        MATTERMOST_SERVER_URL_ENV,
        MATTERMOST_AUTH_TOKEN_ENV,
        MATTERMOST_DEFAULT_CHANNEL_ENV,
        MATTERMOST_WEBHOOK_URL_ENV,
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv(MATTERMOST_WEBHOOK_URL_ENV, "https://chat.example.com/hooks/abc")

    assert "mattermost" in load_env_integration_services()
    env_records = load_env_integrations()
    mm_record = next(r for r in env_records if r.get("service") == "mattermost")
    assert mm_record["credentials"]["webhook_url"] == "https://chat.example.com/hooks/abc"


# ---------------------------------------------------------------------------
# verify_mattermost
# ---------------------------------------------------------------------------

_VALID_CONFIG = {
    "server_url": "https://chat.example.com",
    "auth_token": "tok",
    "default_channel": "chan-incidents",
}


def _mock_response(status_code: int, body: Any) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    if isinstance(body, Exception):
        resp.json.side_effect = body
    else:
        resp.json.return_value = body
    return resp


def test_verify_missing_server_url() -> None:
    result = verify_mattermost("local env", {"auth_token": "tok"})
    assert result["status"] == "missing"
    assert "server_url" in result["detail"]


def test_verify_missing_auth_token() -> None:
    result = verify_mattermost("local env", {"server_url": "https://chat.example.com"})
    assert result["status"] == "missing"
    assert "auth_token" in result["detail"]


def test_verify_passes_with_channel_and_reports_username(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def _fake_get(url: str, *, headers: dict[str, str], timeout: int) -> MagicMock:
        captured["url"] = url
        captured["headers"] = headers
        return _mock_response(HTTPStatus.OK, {"username": "opensre.bot"})

    monkeypatch.setattr("integrations.mattermost.verifier.httpx.get", _fake_get)
    result = verify_mattermost("local env", _VALID_CONFIG)

    assert result["status"] == "passed"
    assert "@opensre.bot" in result["detail"]
    assert captured["url"] == "https://chat.example.com/api/v4/users/me"
    assert captured["headers"] == {"Authorization": "Bearer tok"}


def test_verify_downgrades_to_missing_when_default_channel_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "integrations.mattermost.verifier.httpx.get",
        lambda *_a, **_kw: _mock_response(HTTPStatus.OK, {"username": "opensre.bot"}),
    )
    result = verify_mattermost(
        "local env",
        {"server_url": "https://chat.example.com", "auth_token": "tok", "default_channel": None},
    )
    assert result["status"] == "missing"
    assert "default_channel" in result["detail"]


def test_verify_reports_invalid_credentials_on_401(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "integrations.mattermost.verifier.httpx.get",
        lambda *_a, **_kw: _mock_response(HTTPStatus.UNAUTHORIZED, {}),
    )
    result = verify_mattermost("local env", _VALID_CONFIG)
    assert result["status"] == "failed"
    assert "invalid or expired" in result["detail"]


def test_verify_reports_unexpected_status(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "integrations.mattermost.verifier.httpx.get",
        lambda *_a, **_kw: _mock_response(HTTPStatus.SERVICE_UNAVAILABLE, {}),
    )
    result = verify_mattermost("local env", _VALID_CONFIG)
    assert result["status"] == "failed"
    assert "HTTP 503" in result["detail"]


def test_verify_reports_connection_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def _raise(*_a: Any, **_kw: Any) -> None:
        raise ConnectionError("connection refused")

    monkeypatch.setattr("integrations.mattermost.verifier.httpx.get", _raise)
    result = verify_mattermost("local env", _VALID_CONFIG)
    assert result["status"] == "failed"
    assert "connection refused" in result["detail"]


def test_verify_fails_on_non_json_body(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "integrations.mattermost.verifier.httpx.get",
        lambda *_a, **_kw: _mock_response(HTTPStatus.OK, ValueError("not json")),
    )
    result = verify_mattermost("local env", _VALID_CONFIG)
    assert result["status"] == "failed"
    assert "non-JSON" in result["detail"]


_WEBHOOK_CONFIG = {"webhook_url": "https://chat.example.com/hooks/secret-hook-id"}


def test_verify_webhook_passes_on_mattermost_400_error_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def _fake_post(url: str, **kw: Any) -> MagicMock:
        captured["url"] = url
        captured["json"] = kw.get("json")
        return _mock_response(
            HTTPStatus.BAD_REQUEST,
            {"id": "web.incoming_webhook.general.app_error"},
        )

    monkeypatch.setattr("integrations.mattermost.verifier.httpx.post", _fake_post)
    result = verify_mattermost("local env", _WEBHOOK_CONFIG)

    assert result["status"] == "passed"
    assert captured["url"] == _WEBHOOK_CONFIG["webhook_url"]
    assert captured["json"] == {}


def test_verify_webhook_fails_on_generic_400_without_mattermost_error_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "integrations.mattermost.verifier.httpx.post",
        lambda *_a, **_kw: _mock_response(HTTPStatus.BAD_REQUEST, {"id": "other.error"}),
    )
    result = verify_mattermost("local env", _WEBHOOK_CONFIG)
    assert result["status"] == "failed"
    assert "web.incoming_webhook." in result["detail"]


def test_verify_webhook_fails_on_404(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "integrations.mattermost.verifier.httpx.post",
        lambda *_a, **_kw: _mock_response(HTTPStatus.NOT_FOUND, {}),
    )
    result = verify_mattermost("local env", _WEBHOOK_CONFIG)
    assert result["status"] == "failed"
    assert "404" in result["detail"]


def test_verify_webhook_connection_error_redacts_webhook_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    webhook_url = _WEBHOOK_CONFIG["webhook_url"]

    def _raise(*_a: Any, **_kw: Any) -> None:
        raise ConnectionError(f"failed to connect to {webhook_url}")

    monkeypatch.setattr("integrations.mattermost.verifier.httpx.post", _raise)
    result = verify_mattermost("local env", _WEBHOOK_CONFIG)

    assert result["status"] == "failed"
    assert webhook_url not in result["detail"]
    assert "<redacted>" in result["detail"]
