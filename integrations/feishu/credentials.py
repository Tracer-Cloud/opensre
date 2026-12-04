"""Feishu / Lark credential resolution for message delivery and triage.

``domain``/``app_id``/``app_secret``/``webhook_url``/``webhook_secret`` reuse
the scheduler's resolver
(:func:`infrastructure.scheduling.scheduler.credentials.resolve_feishu_credentials`)
so task-params > integration-store > environment precedence stays identical
across scheduled tasks and agent tools. This module adds default ``chat_id``
resolution (explicit override -> store ``default_chat_id`` ->
``FEISHU_DEFAULT_CHAT_ID`` env) and raises a setup-friendly error when
nothing usable is configured.

Routing rule: App credentials (``app_id`` + ``app_secret``) with a ``chat_id``
are preferred; the custom bot incoming webhook (fixed destination) is the
fallback only when App credentials are absent.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field

from config.constants.feishu import DEFAULT_FEISHU_DOMAIN, FEISHU_DEFAULT_CHAT_ID_ENV
from infrastructure.errors import OpenSREError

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
) -> FeishuCredentials:
    """Resolve Feishu / Lark credentials for message delivery.

    Raises :class:`OpenSREError` with a setup-friendly suggestion when
    neither a usable App+chat_id combination nor a webhook is configured.
    """
    from infrastructure.scheduling.scheduler.credentials import resolve_feishu_credentials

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
