"""Credential resolution, OpenAPI fetching, and payload formatting for Feishu reads."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from config.constants.feishu import DEFAULT_FEISHU_DOMAIN
from infrastructure.errors import OpenSREError
from integrations.feishu.credentials import load_credentials_from_env
from integrations.feishu.delivery import list_feishu_messages


@dataclass(frozen=True)
class FeishuReadTarget:
    """Resolved App credentials and container ID for reading Feishu / Lark messages."""

    domain: str = DEFAULT_FEISHU_DOMAIN
    app_id: str = ""
    app_secret: str = ""
    chat_id: str = ""

    def __repr__(self) -> str:
        return (
            "FeishuReadTarget("
            f"domain={self.domain!r}, "
            f"app_id={self.app_id!r}, "
            f"chat_id={self.chat_id!r}, "
            "app_secret=<redacted>)"
        )


def resolve_read_target(chat_id: str) -> tuple[FeishuReadTarget | None, str]:
    """Resolve App credentials and container ID via the shared Feishu resolver."""
    try:
        creds = load_credentials_from_env(chat_id_override=chat_id or None, require_app=True)
    except OpenSREError as exc:
        return None, str(exc)

    return (
        FeishuReadTarget(
            domain=creds.domain,
            app_id=creds.app_id,
            app_secret=creds.app_secret,
            chat_id=creds.chat_id,
        ),
        "",
    )


def _format_post_element(elem: dict[str, Any]) -> str:
    """Render one Feishu rich-text ``post`` element while preserving link destinations."""
    href = str(elem.get("href") or "").strip()
    raw_text = str(elem.get("text") or "")
    if href:
        label = raw_text.strip()
        if label and label != href:
            return f"[{label}]({href})"
        return href
    return raw_text or str(elem.get("user_name") or "")


def _extract_post_text(parsed: dict[str, Any]) -> str:
    """Extract readable text from a Feishu rich-text ``post`` payload."""
    parts: list[str] = []
    title = str(parsed.get("title") or "").strip()
    if title:
        parts.append(title)
    content_rows = parsed.get("content")
    if isinstance(content_rows, list):
        for row in content_rows:
            if not isinstance(row, list):
                continue
            row_text = "".join(
                _format_post_element(elem) for elem in row if isinstance(elem, dict)
            ).strip()
            if row_text:
                parts.append(row_text)
    return "\n".join(parts)


def _extract_card_text(parsed: dict[str, Any]) -> str:
    """Extract readable text from a Feishu ``interactive`` card payload."""
    parts: list[str] = []
    header = parsed.get("header")
    if isinstance(header, dict):
        title_obj = header.get("title")
        if isinstance(title_obj, dict) and title_obj.get("content"):
            parts.append(str(title_obj["content"]).strip())
    elements = parsed.get("elements")
    if isinstance(elements, list):
        for elem in elements:
            if not isinstance(elem, dict):
                continue
            text_obj = elem.get("text")
            if isinstance(text_obj, dict) and text_obj.get("content"):
                parts.append(str(text_obj["content"]).strip())
    return "\n".join(part for part in parts if part)


def extract_message_text(raw_item: dict[str, Any]) -> str:
    """Normalize text from Feishu ``text``, ``post``, or ``interactive`` payloads."""
    body = raw_item.get("body")
    if not isinstance(body, dict):
        return ""
    content = body.get("content")
    if not isinstance(content, str) or not content.strip():
        return ""
    try:
        parsed = json.loads(content)
    except Exception:
        return content
    if not isinstance(parsed, dict):
        return content
    if "text" in parsed:
        return str(parsed["text"])
    if "content" in parsed and isinstance(parsed.get("content"), list):
        extracted = _extract_post_text(parsed)
        if extracted:
            return extracted
    if "elements" in parsed or "header" in parsed:
        extracted = _extract_card_text(parsed)
        if extracted:
            return extracted
    return content


def format_message(item: dict[str, Any]) -> dict[str, str]:
    sender = item.get("sender")
    sender_id = str(sender.get("id") or "") if isinstance(sender, dict) else ""
    return {
        "message_id": str(item.get("message_id") or ""),
        "root_id": str(item.get("root_id") or ""),
        "parent_id": str(item.get("parent_id") or ""),
        "thread_id": str(item.get("thread_id") or ""),
        "sender_id": sender_id,
        "create_time": str(item.get("create_time") or ""),
        "msg_type": str(item.get("msg_type") or ""),
        "text": extract_message_text(item),
    }


def fetch_messages(
    target: FeishuReadTarget,
    *,
    limit: int,
    container_id_type: str,
) -> tuple[bool, str, list[dict[str, str]]]:
    ok, error, items = list_feishu_messages(
        target.domain,
        target.chat_id,
        target.app_id,
        target.app_secret,
        limit=limit,
        container_id_type=container_id_type,
    )
    if not ok:
        return False, error, []
    return True, "", [format_message(item) for item in items]
