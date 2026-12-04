"""Stable result shapes for Feishu / Lark message reads."""

from __future__ import annotations

from typing import Any

from integrations.feishu.tools.feishu_list_messages_tool.constants import SOURCE


def failed_result(
    *,
    available: bool,
    error: str,
    error_type: str,
    chat_id: str = "",
) -> dict[str, Any]:
    return {
        "source": SOURCE,
        "available": available,
        "status": "failed",
        "chat_id": chat_id,
        "messages": [],
        "message_count": 0,
        "truncated": False,
        "error": error,
        "error_type": error_type,
    }


def read_result(
    *,
    chat_id: str,
    messages: list[dict[str, str]],
    truncated: bool,
) -> dict[str, Any]:
    # A success result must NOT carry an "error" key: summary/accounting helpers
    # inspect "error" in output.
    return {
        "source": SOURCE,
        "available": True,
        "status": "ok",
        "chat_id": chat_id,
        "messages": messages,
        "message_count": len(messages),
        "truncated": truncated,
    }
