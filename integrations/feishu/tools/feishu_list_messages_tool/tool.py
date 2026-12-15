"""Agent-callable Feishu / Lark read-messages tool for incident context."""

from __future__ import annotations

from typing import Any

from core.domain.types.tools import ToolSurface
from core.tool import BaseTool, SideEffectLevel
from core.tool_framework import tool
from integrations.feishu.credentials import feishu_source_available
from integrations.feishu.tools.feishu_list_messages_tool.constants import (
    DEFAULT_MESSAGE_LIMIT,
    SOURCE,
)
from integrations.feishu.tools.feishu_list_messages_tool.reader import (
    fetch_messages,
    resolve_read_target,
)
from integrations.feishu.tools.feishu_list_messages_tool.results import (
    failed_result,
    read_result,
)
from integrations.feishu.tools.feishu_list_messages_tool.validation import (
    clamp_limit,
    normalize_optional_text,
    validate_container_id_type,
)


class FeishuListMessagesTool(BaseTool):
    """Read recent messages from a Feishu / Lark chat or thread."""

    name = "feishu_list_messages"
    source = SOURCE
    description = (
        "Read recent messages from a Feishu / Lark chat or thread via App OpenAPI "
        "to gather incident context or summarize ongoing discussions."
    )
    use_cases = [
        "Fetching recent messages from a Feishu / Lark incident channel",
        "Reading thread replies to summarize incident timeline and responder updates",
    ]
    requires = ["feishu"]
    side_effect_level = SideEffectLevel.READ_ONLY
    surfaces = (ToolSurface.CHAT, ToolSurface.ACTION)
    concurrency_safe = True
    requires_approval = False
    input_schema = {
        "type": "object",
        "properties": {
            "chat_id": {
                "type": "string",
                "description": (
                    "Feishu / Lark chat_id (e.g. oc_xxx) or thread_id (e.g. omt_xxx). "
                    "Defaults to the configured default_chat_id when omitted."
                ),
            },
            "container_id_type": {
                "type": "string",
                "enum": ["chat", "thread"],
                "description": "Container type: 'chat' (default) or 'thread'.",
            },
            "limit": {
                "type": "integer",
                "description": "Maximum number of recent messages to retrieve (1-50, default 20).",
            },
        },
        "required": [],
    }
    outputs = {
        "status": "'ok' or 'failed'",
        "chat_id": "Feishu / Lark container ID queried",
        "messages": "List of recent message summaries (message_id, sender_id, create_time, msg_type, text)",
        "message_count": "Number of messages returned",
        "truncated": "True when the page limit was reached and older messages may exist",
        "error": "Error message when status is 'failed'",
        "error_type": "Stable failure class: validation_error, configuration_error, or api_error",
    }

    def is_available(self, sources: dict[str, Any]) -> bool:
        return feishu_source_available(sources, require_app=True)

    # extract_params intentionally stays empty. It is serialized into tool-call
    # traces, so Feishu credentials must be resolved inside run() only.

    def run(
        self,
        chat_id: str = "",
        container_id_type: str = "chat",
        limit: int = DEFAULT_MESSAGE_LIMIT,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        normalized_chat_id = normalize_optional_text(chat_id)
        valid_type, c_type, type_error = validate_container_id_type(container_id_type)
        if not valid_type:
            return failed_result(
                available=True,
                error=type_error,
                error_type="validation_error",
                chat_id=normalized_chat_id,
            )

        target, resolution_error = resolve_read_target(normalized_chat_id)
        if target is None:
            return failed_result(
                available=False,
                error=resolution_error,
                error_type="configuration_error",
                chat_id=normalized_chat_id,
            )

        page_size = clamp_limit(limit)
        ok, error, messages = fetch_messages(
            target,
            limit=page_size,
            container_id_type=c_type,
        )
        if not ok:
            return failed_result(
                available=True,
                error=error,
                error_type="api_error",
                chat_id=target.chat_id,
            )

        return read_result(
            chat_id=target.chat_id,
            messages=messages,
            truncated=len(messages) >= page_size,
        )


feishu_list_messages = tool(
    FeishuListMessagesTool(),
    surfaces=(ToolSurface.CHAT, ToolSurface.ACTION),
)
