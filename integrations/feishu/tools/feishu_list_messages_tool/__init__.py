"""Registry entrypoint for the Feishu / Lark list-messages tool."""

from __future__ import annotations

from integrations.feishu.tools.feishu_list_messages_tool.tool import (
    FeishuListMessagesTool,
    feishu_list_messages,
)

TOOL_MODULES = ("tool",)

__all__ = ["FeishuListMessagesTool", "TOOL_MODULES", "feishu_list_messages"]
