"""Feishu / Lark credential resolution for message delivery and triage.

``domain``/``app_id``/``app_secret``/``webhook_url``/``webhook_secret`` use
:func:`infrastructure.scheduling.scheduler.credentials.resolve_service_credentials`
so task-params > integration-store > environment precedence stays identical
across scheduled tasks and agent tools. This module adds default ``chat_id``
resolution (explicit override -> store ``default_chat_id`` ->
``FEISHU_DEFAULT_CHAT_ID`` env) and raises a setup-friendly error when
nothing usable is configured.

Routing rule: App credentials (``app_id`` + ``app_secret``) with a ``chat_id``
are preferred; the custom bot incoming webhook (fixed destination) is the
fallback only when App credentials are absent (unless ``require_app=True``).
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from config.constants.feishu import (
    DEFAULT_FEISHU_DOMAIN,
    FEISHU_APP_ID_ENV,
    FEISHU_APP_SECRET_ENV,
    FEISHU_DEFAULT_CHAT_ID_ENV,
    FEISHU_DOMAIN_ENV,
    FEISHU_WEBHOOK_SECRET_ENV,
    FEISHU_WEBHOOK_URL_ENV,
)
from infrastructure.errors import OpenSREError
from infrastructure.scheduling.scheduler.credentials import resolve_service_credentials

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class FeishuCredentials:
    """Resolved Feishu / Lark delivery target — App mode, webhook mode, or both.

    ``app_secret``, ``webhook_url``, and ``webhook_secret`` are excluded from
    the generated ``__repr__`` so secrets never leak into pytest assertion
    output, tracebacks, or structured log capture.
    """

    domain: str = DEFAULT_FEISHU_DOMAIN
    app_id: str = ""
    app_secret: str = field(default="", repr=False)
    webhook_url: str = field(default="", repr=False)
    webhook_secret: str = field(default="", repr=False)
    chat_id: str = ""

    @property
    def has_app(self) -> bool:
        return bool(self.app_id and self.app_secret)


def resolve_feishu_credentials(task_params: Mapping[str, str] | None = None) -> dict[str, str]:
    """Resolve Feishu / Lark credentials from task params, integration store, or env.

    Priority: task.params > integration store > environment variable (then keyring
    for ``app_secret`` and ``webhook_secret``), applied per key.

    Webhook URLs stay store/env only — never ``resolve_env_credential`` / keyring.
    """
    return resolve_service_credentials(
        "feishu",
        task_params,
        plain_env_vars={
            "domain": FEISHU_DOMAIN_ENV,
            "app_id": FEISHU_APP_ID_ENV,
            "webhook_url": FEISHU_WEBHOOK_URL_ENV,
        },
        secret_env_vars={
            "app_secret": FEISHU_APP_SECRET_ENV,
            "webhook_secret": FEISHU_WEBHOOK_SECRET_ENV,
        },
        defaults={"domain": DEFAULT_FEISHU_DOMAIN},
    )


def feishu_source_available(sources: Mapping[str, Any], *, require_app: bool = False) -> bool:
    """Return True when ``sources`` contains usable Feishu / Lark credentials."""
    feishu = sources.get("feishu") or {}
    if not isinstance(feishu, Mapping):
        return False
    nested = feishu.get("config")
    config = nested if isinstance(nested, Mapping) else feishu
    has_app = bool(
        str(config.get("app_id") or "").strip() and str(config.get("app_secret") or "").strip()
    )
    if require_app:
        return has_app
    return has_app or bool(str(config.get("webhook_url") or "").strip())


def _store_default_chat_id() -> str:
    try:
        from integrations.catalog import resolve_effective_integrations

        entry = resolve_effective_integrations().get("feishu", {})
        config = entry.get("config", {}) if isinstance(entry, dict) else {}
        if not isinstance(config, dict):
            return ""
        return str(config.get("default_chat_id") or "").strip()
    except (
        ImportError,
        AttributeError,
        KeyError,
        TypeError,
        ValueError,
        OSError,
        RuntimeError,
    ) as exc:
        logger.debug(
            "Failed to resolve Feishu default_chat_id from the store: %s",
            exc,
            exc_info=True,
        )
        return ""


def _resolve_chat_id(chat_id_override: str | None) -> str:
    stripped_override = chat_id_override.strip() if chat_id_override else ""
    if stripped_override:
        return stripped_override
    store_chat_id = _store_default_chat_id()
    if store_chat_id:
        return store_chat_id
    return os.getenv(FEISHU_DEFAULT_CHAT_ID_ENV, "").strip()


def load_credentials_from_env(
    *,
    chat_id_override: str | None = None,
    require_app: bool = False,
) -> FeishuCredentials:
    """Resolve Feishu / Lark credentials for message delivery or reading.

    Raises :class:`OpenSREError` with a setup-friendly suggestion when
    required credentials or destination ``chat_id`` are missing.
    """
    creds = resolve_feishu_credentials({})
    domain = creds.get("domain") or DEFAULT_FEISHU_DOMAIN
    app_id = creds.get("app_id", "")
    app_secret = creds.get("app_secret", "")
    webhook_url = creds.get("webhook_url", "")
    webhook_secret = creds.get("webhook_secret", "")
    has_app = bool(app_id and app_secret)
    chat_id = _resolve_chat_id(chat_id_override)

    if has_app:
        if chat_id:
            return FeishuCredentials(
                domain=domain,
                app_id=app_id,
                app_secret=app_secret,
                webhook_url=webhook_url,
                webhook_secret=webhook_secret,
                chat_id=chat_id,
            )
        raise OpenSREError(
            "Feishu / Lark has no chat_id to deliver to.",
            suggestion=(
                "Pass --chat-id, set a default chat_id during "
                "`opensre integrations setup feishu`, or export "
                "FEISHU_DEFAULT_CHAT_ID=<chat_id>."
            ),
        )

    if webhook_url:
        if require_app:
            raise OpenSREError(
                "Reading Feishu / Lark messages requires App credentials "
                "(app_id and app_secret); webhook-only setups are outbound-only.",
                suggestion="Configure app_id and app_secret with `opensre integrations setup feishu`.",
            )
        stripped_override = chat_id_override.strip() if chat_id_override else ""
        if stripped_override:
            raise OpenSREError(
                "An explicit chat_id needs Feishu / Lark App credentials.",
                suggestion=(
                    "Configure app_id and app_secret with "
                    "`opensre integrations setup feishu`, or drop --chat-id "
                    "to use the custom bot webhook's fixed destination."
                ),
            )
        return FeishuCredentials(
            domain=domain,
            webhook_url=webhook_url,
            webhook_secret=webhook_secret,
        )

    raise OpenSREError(
        "Feishu / Lark is not configured.",
        suggestion=(
            "Configure Feishu / Lark with `opensre integrations setup feishu` "
            "(or `opensre onboard`), or export FEISHU_APP_ID and FEISHU_APP_SECRET "
            "(or set a webhook URL in setup)."
        ),
    )


__all__ = [
    "FeishuCredentials",
    "feishu_source_available",
    "load_credentials_from_env",
    "resolve_feishu_credentials",
]
