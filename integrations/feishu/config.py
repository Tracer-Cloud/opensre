"""Feishu / Lark configuration normalization and catalog classification."""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import urlparse

from config.constants.feishu import DEFAULT_FEISHU_DOMAIN
from integrations._validation_helpers import report_classify_failure
from integrations.config_models import FeishuConfig

logger = logging.getLogger(__name__)


def normalize_feishu_domain(domain: object) -> str:
    """Normalize a Feishu / Lark API domain or URL to a bare lowercase host."""
    stripped = str(domain or DEFAULT_FEISHU_DOMAIN).strip().lower()
    if not stripped:
        return DEFAULT_FEISHU_DOMAIN
    if stripped.startswith(("http://", "https://")):
        stripped = urlparse(stripped).netloc.lower()
    return stripped.rstrip("/") or DEFAULT_FEISHU_DOMAIN


def classify(credentials: dict[str, Any], record_id: str) -> tuple[FeishuConfig | None, str | None]:
    has_auth = (credentials.get("app_secret") or "").strip() or (
        credentials.get("webhook_url") or ""
    ).strip()
    if not has_auth:
        return None, None
    try:
        cfg = FeishuConfig.model_validate(
            {
                "domain": credentials.get("domain") or DEFAULT_FEISHU_DOMAIN,
                "app_id": credentials.get("app_id", ""),
                "app_secret": credentials.get("app_secret", ""),
                "webhook_url": credentials.get("webhook_url", ""),
                "webhook_secret": credentials.get("webhook_secret", ""),
                "default_chat_id": credentials.get("default_chat_id"),
            }
        )
    except Exception as exc:
        report_classify_failure(exc, logger=logger, integration="feishu", record_id=record_id)
        return None, None
    return cfg, "feishu"


__all__ = [
    "FeishuConfig",
    "classify",
    "normalize_feishu_domain",
]
