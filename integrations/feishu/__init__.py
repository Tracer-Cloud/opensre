"""Feishu / Lark integration classifier and package exports."""

from __future__ import annotations

import logging
from typing import Any

from config.constants.feishu import DEFAULT_FEISHU_DOMAIN
from integrations._validation_helpers import report_classify_failure
from integrations.config_models import FeishuConfig
from integrations.feishu.credentials import load_credentials_from_env
from integrations.feishu.setup import FEISHU_SETUP

logger = logging.getLogger(__name__)


def classify(
    credentials: dict[str, Any], record_id: str
) -> tuple[FeishuConfig | None, str | None]:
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
    "FEISHU_SETUP",
    "classify",
    "load_credentials_from_env",
]
