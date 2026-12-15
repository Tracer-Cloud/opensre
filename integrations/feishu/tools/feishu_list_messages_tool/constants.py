"""Shared constants for Feishu / Lark message-reading tools."""

from __future__ import annotations

from core.domain.types.evidence import EvidenceSource

SOURCE: EvidenceSource = "feishu"
DEFAULT_MESSAGE_LIMIT = 20
MAX_MESSAGE_LIMIT = 50
VALID_CONTAINER_TYPES = frozenset({"chat", "thread"})
