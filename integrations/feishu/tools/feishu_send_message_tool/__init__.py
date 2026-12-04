"""Registry entrypoint for the Feishu / Lark send-message tool."""

from __future__ import annotations

from integrations.feishu.tools.feishu_send_message_tool.tool import (
    FeishuSendMessageTool,
    feishu_send_message,
)

TOOL_MODULES = ("tool",)

__all__ = ["FeishuSendMessageTool", "TOOL_MODULES", "feishu_send_message"]
