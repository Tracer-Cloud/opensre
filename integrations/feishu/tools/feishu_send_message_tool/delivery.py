"""Credential resolution and transport dispatch for Feishu / Lark messages."""

from __future__ import annotations

from typing import Any

from config.constants.feishu import DEFAULT_FEISHU_DOMAIN
from integrations.feishu.delivery import post_feishu_message, post_feishu_webhook
from integrations.feishu.tools.feishu_send_message_tool.models import FeishuDeliveryTarget


def _resolved_config() -> dict[str, Any]:
    from integrations.catalog import resolve_effective_integrations

    entry = resolve_effective_integrations().get("feishu") or {}
    config = entry.get("config") if isinstance(entry, dict) else {}
    return config if isinstance(config, dict) else {}


def resolve_target(chat_id: str) -> tuple[FeishuDeliveryTarget | None, str]:
    """Resolve the Feishu / Lark delivery destination from the configured integration."""
    config = _resolved_config()
    if not config:
        return None, "Feishu / Lark is not configured."

    domain = str(config.get("domain") or DEFAULT_FEISHU_DOMAIN).strip()
    app_id = str(config.get("app_id") or "").strip()
    app_secret = str(config.get("app_secret") or "").strip()
    webhook_url = str(config.get("webhook_url") or "").strip()
    webhook_secret = str(config.get("webhook_secret") or "").strip()
    resolved_chat_id = chat_id or str(config.get("default_chat_id") or "").strip()
    has_app = bool(app_id and app_secret)

    if has_app:
        if resolved_chat_id:
            return (
                FeishuDeliveryTarget(
                    mode="app",
                    domain=domain,
                    app_id=app_id,
                    app_secret=app_secret,
                    chat_id=resolved_chat_id,
                ),
                "",
            )
        return None, (
            "No chat_id to deliver to: pass a chat_id or configure a default_chat_id "
            "(FEISHU_DEFAULT_CHAT_ID)."
        )

    if webhook_url:
        if chat_id:
            return None, (
                "An explicit chat_id needs Feishu / Lark App credentials (app_id, app_secret); "
                "the configured custom bot webhook delivers to a fixed destination."
            )
        return (
            FeishuDeliveryTarget(
                mode="webhook",
                domain=domain,
                webhook_url=webhook_url,
                webhook_secret=webhook_secret,
            ),
            "",
        )

    return None, "Feishu / Lark is not configured."


def dispatch_message(
    message: str,
    target: FeishuDeliveryTarget,
    *,
    title: str = "",
    use_card: bool = True,
) -> tuple[bool, str, str]:
    if target.mode == "webhook":
        ok, error = post_feishu_webhook(
            target.webhook_url,
            message,
            webhook_secret=target.webhook_secret,
            title=title or None,
            use_card=use_card,
        )
        return ok, error, ""

    return post_feishu_message(
        target.domain,
        target.chat_id,
        message,
        target.app_id,
        target.app_secret,
        title=title or None,
        use_card=use_card,
    )
