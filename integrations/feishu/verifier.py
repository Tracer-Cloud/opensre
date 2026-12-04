"""Feishu / Lark integration verifier — tenant_access_token & webhook probes."""

from __future__ import annotations

from http import HTTPStatus
from typing import Any

import httpx

from config.constants.feishu import ALLOWED_FEISHU_DOMAINS, DEFAULT_FEISHU_DOMAIN
from infrastructure.delivery.notifications.redaction import redact_token
from integrations.feishu.delivery import get_tenant_access_token
from integrations.verification import register_verifier, result


def _verify_webhook(source: str, webhook_url: str) -> dict[str, str]:
    """Non-posting reachability probe for a Feishu / Lark custom bot webhook."""
    try:
        response = httpx.get(webhook_url, timeout=10, follow_redirects=False)
    except Exception as exc:
        safe_error = redact_token(str(exc), webhook_url)
        return result(
            "feishu", source, "failed", f"Feishu / Lark webhook unreachable: {safe_error}"
        )

    if response.status_code == HTTPStatus.NOT_FOUND:
        return result(
            "feishu",
            source,
            "failed",
            "Feishu / Lark webhook returned 404; the URL looks invalid.",
        )
    if response.status_code in {
        HTTPStatus.OK,
        HTTPStatus.BAD_REQUEST,
        HTTPStatus.FORBIDDEN,
        HTTPStatus.METHOD_NOT_ALLOWED,
    }:
        return result(
            "feishu",
            source,
            "passed",
            f"Feishu / Lark webhook endpoint reachable (HTTP {response.status_code}) "
            "using a non-posting probe.",
        )
    return result(
        "feishu",
        source,
        "failed",
        f"Feishu / Lark webhook probe returned unexpected HTTP {response.status_code}.",
    )


@register_verifier("feishu")
def verify_feishu(source: str, config: dict[str, Any]) -> dict[str, str]:
    domain = str(config.get("domain") or DEFAULT_FEISHU_DOMAIN).strip().lower()
    if domain.startswith(("http://", "https://")):
        domain = domain.split("://", 1)[1].rstrip("/")
    if domain not in ALLOWED_FEISHU_DOMAINS:
        return result(
            "feishu",
            source,
            "failed",
            f"Invalid Feishu / Lark domain '{domain}'. Expected open.feishu.cn or open.larksuite.com.",
        )

    app_id = str(config.get("app_id", "")).strip()
    app_secret = str(config.get("app_secret", "")).strip()
    webhook_url = str(config.get("webhook_url", "")).strip()

    if not (app_id and app_secret):
        if webhook_url:
            return _verify_webhook(source, webhook_url)
        if app_id or app_secret:
            return result("feishu", source, "missing", "Missing app_id or app_secret.")
        return result(
            "feishu",
            source,
            "missing",
            "Missing app_id/app_secret or webhook_url.",
        )

    ok, error, _token = get_tenant_access_token(
        domain,
        app_id,
        app_secret,
        force_refresh=True,
    )
    if not ok:
        return result(
            "feishu",
            source,
            "failed",
            f"Feishu / Lark auth failed on {domain}: {error}",
        )

    return result(
        "feishu",
        source,
        "passed",
        f"Connected to Feishu / Lark ({domain}) via tenant_access_token.",
    )
