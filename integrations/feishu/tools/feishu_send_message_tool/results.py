"""Stable result shapes for Feishu / Lark message delivery."""

from __future__ import annotations

from typing import Any

from integrations.feishu.tools.feishu_send_message_tool.constants import SOURCE
from integrations.feishu.tools.feishu_send_message_tool.models import FeishuDeliveryTarget


def failed_result(
    *,
    available: bool,
    error: str,
    error_type: str,
    chat_id: str = "",
    message_length: int = 0,
) -> dict[str, Any]:
    return {
        "source": SOURCE,
        "available": available,
        "status": "failed",
        "sent": False,
        "error": error,
        "error_type": error_type,
        "chat_id": chat_id,
        "message_id": "",
        "message_length": message_length,
    }


def sent_result(
    *,
    target: FeishuDeliveryTarget,
    message_length: int,
    message_id: str = "",
) -> dict[str, Any]:
    # A success result must NOT carry an "error" key: summary/accounting helpers
    # inspect "error" in output.
    return {
        "source": SOURCE,
        "available": True,
        "status": "sent",
        "sent": True,
        "chat_id": target.display_chat_id,
        "message_id": message_id,
        "message_length": message_length,
    }
