"""Credential resolution and transport dispatch for Feishu / Lark messages."""

from __future__ import annotations

from infrastructure.errors import OpenSREError
from integrations.feishu.credentials import load_credentials_from_env
from integrations.feishu.delivery import post_feishu_message, post_feishu_webhook
from integrations.feishu.tools.feishu_send_message_tool.models import FeishuDeliveryTarget


def resolve_target(chat_id: str) -> tuple[FeishuDeliveryTarget | None, str]:
    """Resolve the Feishu / Lark delivery destination via the shared credential resolver."""
    try:
        creds = load_credentials_from_env(chat_id_override=chat_id or None)
    except OpenSREError as exc:
        return None, str(exc)

    if creds.has_app:
        return (
            FeishuDeliveryTarget(
                mode="app",
                domain=creds.domain,
                app_id=creds.app_id,
                app_secret=creds.app_secret,
                chat_id=creds.chat_id,
            ),
            "",
        )

    return (
        FeishuDeliveryTarget(
            mode="webhook",
            domain=creds.domain,
            webhook_url=creds.webhook_url,
            webhook_secret=creds.webhook_secret,
        ),
        "",
    )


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
