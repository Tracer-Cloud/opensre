"""Input normalization and validation for Feishu / Lark message actions."""

from __future__ import annotations

from infrastructure.delivery.notifications.limits import MAX_MESSAGE_SIZE
from infrastructure.text.truncation import truncate


def normalize_optional_text(value: str) -> str:
    return str(value or "").strip()


def validate_message(message: str) -> tuple[bool, str, str]:
    """Return (valid, normalized-and-truncated message, error)."""
    normalized = str(message or "").strip()
    if not normalized:
        return False, "", "Message cannot be empty."
    return True, truncate(normalized, MAX_MESSAGE_SIZE, suffix="…"), ""
