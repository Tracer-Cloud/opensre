"""Typed models for Feishu / Lark message delivery."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from config.constants.feishu import DEFAULT_FEISHU_DOMAIN


@dataclass(frozen=True)
class FeishuDeliveryTarget:
    """Resolved Feishu / Lark delivery destination.

    ``app_secret``, ``webhook_url``, and ``webhook_secret`` are deliberately
    excluded from repr so failed assertions, tracebacks, or debug logs do not
    leak credentials.
    """

    mode: Literal["app", "webhook"]
    domain: str = DEFAULT_FEISHU_DOMAIN
    app_id: str = ""
    app_secret: str = ""
    chat_id: str = ""
    webhook_url: str = ""
    webhook_secret: str = ""

    @property
    def display_chat_id(self) -> str:
        """Destination for result payloads — never the webhook URL."""
        return self.chat_id if self.mode == "app" else "<webhook destination>"

    def __repr__(self) -> str:
        return (
            "FeishuDeliveryTarget("
            f"mode={self.mode!r}, "
            f"domain={self.domain!r}, "
            f"app_id={self.app_id!r}, "
            f"chat_id={self.chat_id!r}, "
            "app_secret=<redacted>, webhook_url=<redacted>, webhook_secret=<redacted>)"
        )
