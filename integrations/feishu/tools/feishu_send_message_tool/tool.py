"""Agent-callable Feishu / Lark message action."""

from __future__ import annotations

from typing import Any

from core.domain.types.tools import ToolSurface
from core.tool import BaseTool, SideEffectLevel
from core.tool_framework import tool
from integrations.feishu.credentials import feishu_source_available
from integrations.feishu.tools.feishu_send_message_tool.constants import SOURCE
from integrations.feishu.tools.feishu_send_message_tool.delivery import (
    dispatch_message,
    resolve_target,
)
from integrations.feishu.tools.feishu_send_message_tool.results import (
    failed_result,
    sent_result,
)
from integrations.feishu.tools.feishu_send_message_tool.validation import (
    normalize_optional_text,
    validate_message,
)


class FeishuSendMessageTool(BaseTool):
    """Send a message or interactive card via the configured Feishu / Lark integration."""

    name = "feishu_send_message"
    source = SOURCE
    description = (
        "Send a message or interactive card via the configured Feishu / Lark integration. "
        "Use it only when the user asks to send something to Feishu or Lark; do not send "
        "alerts or turn results there on your own. The tool resolves credentials "
        "internally and returns structured delivery status without exposing secrets."
    )
    use_cases = [
        "Sending a user-requested message to the configured Feishu / Lark default chat",
        "Posting an incident notification or summary card the user asked for to a Feishu / Lark chat",
        "Sending a short status update the user asked for after an investigation",
    ]
    requires = ["feishu"]
    side_effect_level = SideEffectLevel.EXTERNAL
    surfaces = (ToolSurface.ACTION,)
    input_schema = {
        "type": "object",
        "properties": {
            "message": {
                "type": "string",
                "description": (
                    "Message body (supports Feishu / Lark markdown when sent as a card). "
                    "Long messages are truncated to the shared 4096-character messaging limit."
                ),
            },
            "chat_id": {
                "type": "string",
                "description": (
                    "Optional Feishu / Lark chat ID (e.g. oc_xxx). Defaults to the configured "
                    "default_chat_id, or the custom bot webhook's fixed destination when only "
                    "a webhook is configured."
                ),
            },
            "title": {
                "type": "string",
                "description": (
                    "Optional header title when sending an interactive card "
                    "(defaults to 'OpenSRE Report')."
                ),
            },
            "use_card": {
                "type": "boolean",
                "description": (
                    "Send as an interactive markdown card (default true) or plain text (false)."
                ),
            },
        },
        "required": ["message"],
    }
    outputs = {
        "status": "delivery dispatch status - 'sent' or 'failed'",
        "sent": "boolean delivery result for easy downstream checks",
        "error": "error detail when status is 'failed'",
        "error_type": "stable failure class: validation_error, configuration_error, or delivery_error",
        "chat_id": "Feishu / Lark destination used for delivery ('<webhook destination>' in webhook mode)",
        "message_id": "Feishu / Lark message ID when sent via App OpenAPI",
        "message_length": (
            "length of the message actually submitted for delivery "
            "(after normalization and 4096-char truncation)"
        ),
    }

    def is_available(self, sources: dict[str, Any]) -> bool:
        return feishu_source_available(sources)

    # extract_params intentionally stays empty. It is serialized into tool-call
    # traces, so Feishu credentials must be resolved inside run() only.

    def run(
        self,
        message: str,
        chat_id: str = "",
        title: str = "",
        use_card: bool = True,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        chat_id = normalize_optional_text(chat_id)
        title = normalize_optional_text(title)
        valid, normalized_message, validation_error = validate_message(message)
        if not valid:
            return failed_result(
                available=True,
                error=validation_error,
                error_type="validation_error",
                chat_id=chat_id,
            )

        target, resolution_error = resolve_target(chat_id)
        if target is None:
            return failed_result(
                available=False,
                error=resolution_error,
                error_type="configuration_error",
                chat_id=chat_id,
                message_length=len(normalized_message),
            )

        ok, error, message_id = dispatch_message(
            normalized_message,
            target,
            title=title,
            use_card=bool(use_card),
        )
        if not ok:
            return failed_result(
                available=True,
                error=error,
                error_type="delivery_error",
                chat_id=target.display_chat_id,
                message_length=len(normalized_message),
            )
        return sent_result(
            target=target,
            message_length=len(normalized_message),
            message_id=message_id,
        )


feishu_send_message = tool(
    FeishuSendMessageTool(),
    surfaces=(ToolSurface.ACTION,),
)
