"""Input normalization and validation for Feishu / Lark message reads."""

from __future__ import annotations

from integrations.feishu.tools.feishu_list_messages_tool.constants import (
    DEFAULT_MESSAGE_LIMIT,
    MAX_MESSAGE_LIMIT,
    VALID_CONTAINER_TYPES,
)


def normalize_optional_text(value: object) -> str:
    return str(value or "").strip()


def validate_container_id_type(value: object) -> tuple[bool, str, str]:
    """Return ``(is_valid, normalized_type, error)`` for ``container_id_type``."""
    normalized = normalize_optional_text(value).lower() or "chat"
    if normalized not in VALID_CONTAINER_TYPES:
        return (
            False,
            "",
            "container_id_type must be 'chat' or 'thread'.",
        )
    return True, normalized, ""


def clamp_limit(limit: object) -> int:
    try:
        value = int(str(limit))
    except (TypeError, ValueError):
        return DEFAULT_MESSAGE_LIMIT
    return max(1, min(value, MAX_MESSAGE_LIMIT))
