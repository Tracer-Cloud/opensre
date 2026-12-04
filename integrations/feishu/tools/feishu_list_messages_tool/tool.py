"""Agent-callable Feishu / Lark read-messages tool for incident context."""

from __future__ import annotations

import json
from typing import Any

from config.constants.feishu import DEFAULT_FEISHU_DOMAIN
from core.domain.types.evidence import EvidenceSource
from core.domain.types.tools import ToolSurface
from core.tool import BaseTool, SideEffectLevel
from core.tool_framework import tool
from integrations.feishu.delivery import list_feishu_messages

SOURCE: EvidenceSource = "feishu"


def _resolved_config() -> dict[str, Any]:
    from integrations.catalog import resolve_effective_integrations

    entry = resolve_effective_integrations().get("feishu") or {}
    config = entry.get("config") if isinstance(entry, dict) else {}
    return config if isinstance(config, dict) else {}


def _extract_text(raw_item: dict[str, Any]) -> str:
    body = raw_item.get("body")
    if not isinstance(body, dict):
        return ""
    content = body.get("content")
    if not isinstance(content, str) or not content.strip():
        return ""
    try:
        parsed = json.loads(content)
        if isinstance(parsed, dict) and "text" in parsed:
            return str(parsed["text"])
    except Exception:
        pass
    return content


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
        "messages": "List of recent message summaries (message_id, create_time, msg_type, text)",
        "error": "Error message when status is 'failed'",
    }

    def is_available(self, sources: dict[str, Any]) -> bool:
        feishu = sources.get("feishu") or {}
        return bool(feishu.get("app_id") and feishu.get("app_secret"))

    def run(
        self,
        chat_id: str = "",
        container_id_type: str = "chat",
        limit: int = 20,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        config = _resolved_config()
        domain = str(config.get("domain") or DEFAULT_FEISHU_DOMAIN).strip()
        app_id = str(config.get("app_id") or "").strip()
        app_secret = str(config.get("app_secret") or "").strip()
        resolved_chat_id = str(chat_id or "").strip() or str(
            config.get("default_chat_id") or ""
        ).strip()

        if not (app_id and app_secret):
            return {
                "source": SOURCE,
                "available": False,
                "status": "failed",
                "chat_id": resolved_chat_id,
                "messages": [],
                "error": (
                    "Reading Feishu / Lark messages requires App credentials "
                    "(app_id and app_secret); webhook-only setups are outbound-only."
                ),
            }

        if not resolved_chat_id:
            return {
                "source": SOURCE,
                "available": False,
                "status": "failed",
                "chat_id": "",
                "messages": [],
                "error": (
                    "No chat_id provided and no default_chat_id is configured."
                ),
            }

        c_type = "thread" if str(container_id_type).strip().lower() == "thread" else "chat"
        ok, error, items = list_feishu_messages(
            domain,
            resolved_chat_id,
            app_id,
            app_secret,
            limit=limit,
            container_id_type=c_type,
        )
        if not ok:
            return {
                "source": SOURCE,
                "available": True,
                "status": "failed",
                "chat_id": resolved_chat_id,
                "messages": [],
                "error": error,
            }

        formatted = [
            {
                "message_id": str(item.get("message_id") or ""),
                "root_id": str(item.get("root_id") or ""),
                "parent_id": str(item.get("parent_id") or ""),
                "thread_id": str(item.get("thread_id") or ""),
                "create_time": str(item.get("create_time") or ""),
                "msg_type": str(item.get("msg_type") or ""),
                "text": _extract_text(item),
            }
            for item in items
        ]
        return {
            "source": SOURCE,
            "available": True,
            "status": "ok",
            "chat_id": resolved_chat_id,
            "messages": formatted,
            "error": "",
        }


feishu_list_messages = tool(
    FeishuListMessagesTool(),
    surfaces=(ToolSurface.CHAT, ToolSurface.ACTION),
)
