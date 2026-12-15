from __future__ import annotations

import base64
import hashlib
import hmac
from http import HTTPStatus
from typing import Any
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from infrastructure.delivery.notifications.delivery_transport import DeliveryResponse
from infrastructure.errors import OpenSREError
from infrastructure.scheduling.scheduler.delivery import (
    delivery_provider_ready,
    task_can_deliver,
)
from infrastructure.scheduling.scheduler.types import Provider, ScheduledTask, TaskKind
from integrations.config_models import FeishuConfig
from integrations.feishu import classify
from integrations.feishu.credentials import load_credentials_from_env, resolve_feishu_credentials
from integrations.feishu.delivery import (
    _TOKEN_CACHE,
    build_webhook_signature,
    get_tenant_access_token,
    post_feishu_message,
    post_feishu_webhook,
)
from integrations.feishu.scheduled_delivery import FeishuScheduledDelivery
from integrations.feishu.verifier import verify_feishu


@pytest.fixture(autouse=True)
def _clear_token_cache() -> None:
    _TOKEN_CACHE.clear()


# ---------------------------------------------------------------------------
# FeishuConfig
# ---------------------------------------------------------------------------


def test_config_accepts_feishu_and_lark_domains() -> None:
    feishu_cfg = FeishuConfig.model_validate(
        {"domain": "open.feishu.cn", "app_id": "cli_123", "app_secret": "sec_123"}
    )
    lark_cfg = FeishuConfig.model_validate(
        {"domain": "https://open.larksuite.com/", "app_id": "cli_123", "app_secret": "sec_123"}
    )
    assert feishu_cfg.domain == "open.feishu.cn"
    assert lark_cfg.domain == "open.larksuite.com"


def test_config_rejects_unknown_domain() -> None:
    with pytest.raises(ValidationError):
        FeishuConfig.model_validate(
            {"domain": "evil.example.com", "app_id": "cli_123", "app_secret": "sec_123"}
        )


def test_config_rejects_incomplete_app_credentials_without_webhook() -> None:
    with pytest.raises(ValidationError):
        FeishuConfig.model_validate({"app_id": "cli_123", "app_secret": "   "})


def test_config_accepts_webhook_only() -> None:
    cfg = FeishuConfig.model_validate(
        {"webhook_url": "https://open.feishu.cn/open-apis/bot/v2/hook/abc"}
    )
    assert cfg.webhook_url == "https://open.feishu.cn/open-apis/bot/v2/hook/abc"
    assert cfg.app_secret == ""


def test_config_rejects_invalid_webhook_url() -> None:
    with pytest.raises(ValidationError):
        FeishuConfig.model_validate({"webhook_url": "open.feishu.cn/hook/abc"})


# ---------------------------------------------------------------------------
# classify
# ---------------------------------------------------------------------------


def test_classify_returns_config_for_valid_app_credentials() -> None:
    cfg, key = classify(
        {
            "domain": "open.larksuite.com",
            "app_id": "cli_123",
            "app_secret": "sec_123",
            "default_chat_id": "oc_456",
        },
        record_id="rec-1",
    )
    assert key == "feishu"
    assert cfg is not None
    assert cfg.domain == "open.larksuite.com"
    assert cfg.default_chat_id == "oc_456"


def test_classify_skips_when_auth_missing() -> None:
    assert classify({"app_id": "cli_123"}, record_id="rec-1") == (None, None)


def test_classify_validation_error_returns_none_and_reports() -> None:
    secret_value = "super-secret-app-secret"
    with patch("infrastructure.observability.errors.boundary.capture_exception") as mock_report:
        result = classify(
            {"domain": "invalid.domain", "app_id": "cli_123", "app_secret": secret_value},
            record_id="rec-feishu",
        )

    assert result == (None, None)
    assert mock_report.call_count == 1
    exc_arg = mock_report.call_args.args[0]
    assert not isinstance(exc_arg, ValidationError)
    assert str(exc_arg) == "feishu config validation failed"
    assert secret_value not in str(exc_arg)


# ---------------------------------------------------------------------------
# Delivery & HMAC signing
# ---------------------------------------------------------------------------


def test_build_webhook_signature_matches_feishu_spec() -> None:
    ts, sign = build_webhook_signature("my_secret", timestamp=1700000000)
    assert ts == "1700000000"
    expected = base64.b64encode(
        hmac.new(b"1700000000\nmy_secret", digestmod=hashlib.sha256).digest()
    ).decode("utf-8")
    assert sign == expected


def test_post_feishu_message_caches_token_and_posts_card(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []

    def _fake_post_json(
        *,
        url: str,
        payload: dict[str, Any],
        headers: dict[str, str] | None = None,
        timeout: float = 15.0,
    ) -> DeliveryResponse:
        calls.append({"url": url, "payload": payload, "headers": headers})
        if url.endswith("/tenant_access_token/internal"):
            return DeliveryResponse(
                ok=True,
                status_code=HTTPStatus.OK,
                data={"code": 0, "tenant_access_token": "t-token-1", "expire": 7200},
                text="",
                error="",
            )
        return DeliveryResponse(
            ok=True,
            status_code=HTTPStatus.OK,
            data={"code": 0, "data": {"message_id": "om_msg_1"}},
            text="",
            error="",
        )

    monkeypatch.setattr("integrations.feishu.delivery.post_json", _fake_post_json)
    ok, err, msg_id = post_feishu_message(
        "open.feishu.cn",
        "oc_chat_1",
        "**Incident resolved**",
        "cli_123",
        "sec_123",
        title="Incident Update",
    )
    assert ok is True
    assert err == ""
    assert msg_id == "om_msg_1"
    assert len(calls) == 2
    assert calls[1]["headers"] == {"Authorization": "Bearer t-token-1"}
    assert calls[1]["payload"]["msg_type"] == "interactive"


def test_post_feishu_webhook_includes_hmac_signature(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    def _fake_post_json(*, url: str, payload: dict[str, Any], **_kw: Any) -> DeliveryResponse:
        captured["url"] = url
        captured["payload"] = payload
        return DeliveryResponse(
            ok=True, status_code=HTTPStatus.OK, data={"code": 0}, text="", error=""
        )

    monkeypatch.setattr("integrations.feishu.delivery.post_json", _fake_post_json)
    ok, err = post_feishu_webhook(
        "https://open.feishu.cn/open-apis/bot/v2/hook/xyz",
        "Deploy complete",
        webhook_secret="hook_sec",
        use_card=False,
    )
    assert ok is True
    assert err == ""
    assert captured["payload"]["msg_type"] == "text"
    assert "timestamp" in captured["payload"]
    assert "sign" in captured["payload"]


@pytest.mark.parametrize(
    "response_data",
    [
        {},
        {"msg": "unexpected"},
        {"code": False},
        {"code": None, "StatusCode": 19024, "StatusMessage": "bad sign"},
    ],
)
def test_post_feishu_webhook_rejects_unconfirmed_http_ok(
    monkeypatch: pytest.MonkeyPatch,
    response_data: dict[str, Any],
) -> None:
    monkeypatch.setattr(
        "integrations.feishu.delivery.post_json",
        lambda **_kw: DeliveryResponse(
            ok=True,
            status_code=HTTPStatus.OK,
            data=response_data,
            text="",
            error="",
        ),
    )
    ok, err = post_feishu_webhook(
        "https://open.feishu.cn/open-apis/bot/v2/hook/xyz",
        "Hello",
    )
    assert ok is False
    assert err


# ---------------------------------------------------------------------------
# Verifier & Scheduled Delivery
# ---------------------------------------------------------------------------


def test_verify_feishu_app_mode_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "integrations.feishu.verifier.get_tenant_access_token",
        lambda *_a, **_kw: (True, "", "t-tok"),
    )
    res = verify_feishu(
        "local env",
        {"domain": "open.larksuite.com", "app_id": "cli_1", "app_secret": "sec_1"},
    )
    assert res["status"] == "passed"
    assert (
        res["detail"] == "Connected to Feishu / Lark (open.larksuite.com) via tenant_access_token."
    )


def test_verify_feishu_webhook_redacts_url_on_error(monkeypatch: pytest.MonkeyPatch) -> None:
    hook = "https://open.feishu.cn/open-apis/bot/v2/hook/secret-token"

    def _raise(*_a: Any, **_kw: Any) -> None:
        raise ConnectionError(f"failed reaching {hook}")

    monkeypatch.setattr("integrations.feishu.verifier.httpx.get", _raise)
    res = verify_feishu("local env", {"webhook_url": hook})
    assert res["status"] == "failed"
    assert hook not in res["detail"]
    assert "<redacted>" in res["detail"]


def test_scheduled_delivery_rejects_webhook_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "integrations.feishu.scheduled_delivery.resolve_feishu_credentials",
        lambda _params: {"webhook_url": "https://open.feishu.cn/open-apis/bot/v2/hook/abc"},
    )
    task = ScheduledTask(
        name="Morning Digest",
        kind=TaskKind.SENTRY_MORNING_DIGEST,
        cron="0 9 * * *",
        provider=Provider.FEISHU,
        chat_id="oc_123",
    )
    ok, err, msg_id = FeishuScheduledDelivery().deliver(task, "Hello")
    assert ok is False
    assert msg_id == ""
    assert "App credentials" in err


def test_credentials_and_readiness(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FEISHU_DOMAIN", "open.larksuite.com")
    monkeypatch.setenv("FEISHU_APP_ID", "cli_env")
    monkeypatch.setenv("FEISHU_APP_SECRET", "sec_env")
    monkeypatch.setenv("FEISHU_DEFAULT_CHAT_ID", "oc_env")
    monkeypatch.setattr("integrations.catalog.resolve_effective_integrations", lambda: {})

    resolved = resolve_feishu_credentials({})
    assert resolved["domain"] == "open.larksuite.com"
    assert resolved["app_id"] == "cli_env"
    assert delivery_provider_ready(Provider.FEISHU) is True
    assert task_can_deliver(Provider.FEISHU, chat_id="oc_env") is True

    creds = load_credentials_from_env()
    assert creds.has_app is True
    assert creds.chat_id == "oc_env"
    assert "sec_env" not in repr(creds)


def test_load_credentials_require_app_rejects_webhook_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FEISHU_APP_ID", raising=False)
    monkeypatch.delenv("FEISHU_APP_SECRET", raising=False)
    monkeypatch.setenv("FEISHU_WEBHOOK_URL", "https://open.feishu.cn/open-apis/bot/v2/hook/abc")
    monkeypatch.setattr("integrations.catalog.resolve_effective_integrations", lambda: {})

    with pytest.raises(OpenSREError, match="App credentials"):
        load_credentials_from_env(require_app=True)


def test_cli_mask_redacts_feishu_secrets() -> None:
    from integrations.cli import _mask

    masked = _mask(
        {
            "domain": "open.feishu.cn",
            "app_id": "cli_123",
            "app_secret": "super_secret_app_value",
            "webhook_url": "https://open.feishu.cn/open-apis/bot/v2/hook/secret",
            "webhook_secret": "super_secret_hook_value",
        }
    )
    assert masked["domain"] == "open.feishu.cn"
    assert masked["app_id"] == "cli_123"
    assert masked["app_secret"] == "supe****"
    assert masked["webhook_secret"] == "supe****"
    assert masked["webhook_url"] == "http****"


def test_feishu_setup_modes_scope_fields_and_clear_unselected_mode() -> None:
    from integrations.feishu.setup import FEISHU_SETUP
    from integrations.setup_flow import _collect_credentials

    app_fields = {f.name for f in FEISHU_SETUP.collectable_fields("app")}
    webhook_fields = {f.name for f in FEISHU_SETUP.collectable_fields("webhook")}
    assert app_fields == {"domain", "app_id", "app_secret", "default_chat_id"}
    assert webhook_fields == {"webhook_url", "webhook_secret"}

    # Submitting only webhook-mode values clears app credentials; submitting only
    # app-mode values clears webhook credentials.
    webhook_creds, err = _collect_credentials(
        FEISHU_SETUP,
        {"webhook_url": "https://open.feishu.cn/open-apis/bot/v2/hook/abc"},
    )
    assert err == ""
    assert webhook_creds["app_id"] is None
    assert webhook_creds["app_secret"] is None
    assert webhook_creds["webhook_url"] == "https://open.feishu.cn/open-apis/bot/v2/hook/abc"

    app_creds, err = _collect_credentials(
        FEISHU_SETUP,
        {"domain": "open.larksuite.com", "app_id": "cli_1", "app_secret": "sec_1"},
    )
    assert err == ""
    assert app_creds["webhook_url"] is None
    assert app_creds["webhook_secret"] is None
    assert app_creds["app_id"] == "cli_1"
    assert app_creds["app_secret"] == "sec_1"


def test_load_env_integrations_skips_keyring_secret_without_app_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A keyring-only FEISHU_APP_SECRET without FEISHU_APP_ID in env must not log errors."""
    from integrations._catalog_impl import load_env_integrations

    monkeypatch.delenv("FEISHU_APP_ID", raising=False)
    monkeypatch.delenv("FEISHU_APP_SECRET", raising=False)
    monkeypatch.delenv("FEISHU_WEBHOOK_URL", raising=False)
    monkeypatch.setattr(
        "integrations._catalog_impl.resolve_env_credential",
        lambda name, **_kw: "keyring_secret" if name == "FEISHU_APP_SECRET" else "",
    )
    with patch("integrations._catalog_impl._report_env_loader_failure") as mock_report:
        records = load_env_integrations()

    assert not any(r.get("type") == "feishu" for r in records)
    mock_report.assert_not_called()


def test_app_secret_is_never_sent_outside_the_official_hosts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    posted: list[str] = []
    monkeypatch.setattr(
        "integrations.feishu.delivery.post_json", lambda **kw: posted.append(kw["url"])
    )
    ok, error, token = get_tenant_access_token("http://feishu.example", "cli_1", "sec_1")
    assert (ok, token, posted) == (False, "", [])
    assert "open.feishu.cn" in error
