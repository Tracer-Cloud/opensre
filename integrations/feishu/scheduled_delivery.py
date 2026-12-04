"""Scheduled-delivery adapter: post a scheduled task's message to Feishu / Lark."""

from __future__ import annotations

from config.constants.feishu import DEFAULT_FEISHU_DOMAIN
from infrastructure.delivery.notifications.limits import MAX_MESSAGE_SIZE
from infrastructure.scheduling.scheduler.credentials import resolve_feishu_credentials
from infrastructure.scheduling.scheduler.delivery import strip_html
from infrastructure.scheduling.scheduler.types import ScheduledTask
from infrastructure.text.truncation import truncate
from integrations.feishu.delivery import post_feishu_message


class FeishuScheduledDelivery:
    """Deliver a scheduled task's message via Feishu / Lark's OpenAPI.

    Requires App credentials (``app_id`` + ``app_secret``): scheduled tasks
    carry an explicit ``chat_id``, which a custom bot webhook's fixed
    destination cannot honor, so webhook-only mode is deliberately refused.
    """

    def deliver(self, task: ScheduledTask, message: str) -> tuple[bool, str, str]:
        creds = resolve_feishu_credentials(task.params)
        domain = creds.get("domain") or DEFAULT_FEISHU_DOMAIN
        app_id = creds.get("app_id", "")
        app_secret = creds.get("app_secret", "")
        if not (app_id and app_secret):
            if creds.get("webhook_url"):
                return (
                    False,
                    "Feishu / Lark scheduled delivery targets an explicit chat_id, which "
                    "needs App credentials (app_id, app_secret); the custom bot webhook's "
                    "destination is fixed and cannot honor chat_id",
                    "",
                )
            return False, "Missing app_id or app_secret for Feishu / Lark", ""
        if not task.chat_id:
            return False, "Missing chat_id for Feishu / Lark", ""

        plain_message = truncate(strip_html(message), MAX_MESSAGE_SIZE, suffix="…")
        title = getattr(task, "name", None) or "OpenSRE Scheduled Report"
        ok, error, msg_id = post_feishu_message(
            domain,
            task.chat_id,
            plain_message,
            app_id,
            app_secret,
            title=str(title),
        )
        return (True, "", msg_id) if ok else (False, error, "")
