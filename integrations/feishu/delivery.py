"""Feishu / Lark OpenAPI & Custom Bot Webhook delivery and message-reading helpers."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import threading
import time
from http import HTTPStatus
from typing import Any

import httpx

from config.constants.feishu import ALLOWED_FEISHU_DOMAINS, DEFAULT_FEISHU_DOMAIN
from infrastructure.delivery.notifications.delivery_errors import extract_http_error
from infrastructure.delivery.notifications.delivery_transport import post_json
from infrastructure.delivery.notifications.redaction import redact_token
from integrations.feishu.config import normalize_feishu_domain

logger = logging.getLogger(__name__)

# In-memory cache: (domain, app_id, app_secret) -> (tenant_access_token, expires_at_epoch)
_TOKEN_CACHE: dict[tuple[str, str, str], tuple[str, float]] = {}
_TOKEN_CACHE_LOCK = threading.Lock()
_TOKEN_SAFETY_MARGIN_SECONDS = 300.0


def _is_feishu_success_code(code: Any) -> bool:
    """Return True only for an explicit integer 0 response code (never None or bool)."""
    return not isinstance(code, bool) and code == 0


def _base_url(domain: str) -> str:
    return f"https://{normalize_feishu_domain(domain or DEFAULT_FEISHU_DOMAIN)}"


def build_webhook_signature(secret: str, timestamp: int | None = None) -> tuple[str, str]:
    """Compute Feishu / Lark custom bot webhook ``(timestamp, sign)`` pair.

    Feishu/Lark signs the string ``f"{timestamp}\\n{secret}"`` as the HMAC-SHA256
    key with an empty message body, then Base64-encodes the digest.
    """
    ts = str(int(time.time()) if timestamp is None else timestamp)
    string_to_sign = f"{ts}\n{secret}".encode()
    digest = hmac.new(string_to_sign, digestmod=hashlib.sha256).digest()
    sign = base64.b64encode(digest).decode("utf-8")
    return ts, sign


def build_interactive_card(title: str, markdown_body: str) -> dict[str, Any]:
    """Build a clean Feishu / Lark interactive card payload for reports and summaries."""
    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {"tag": "plain_text", "content": title or "OpenSRE Report"},
            "template": "blue",
        },
        "elements": [
            {
                "tag": "div",
                "text": {"tag": "lark_md", "content": markdown_body},
            }
        ],
    }


def get_tenant_access_token(
    domain: str,
    app_id: str,
    app_secret: str,
    *,
    force_refresh: bool = False,
) -> tuple[bool, str, str]:
    """Fetch (and cache) an internal ``tenant_access_token`` from Feishu / Lark.

    Returns ``(ok, error_message, token)``. The app secret goes only to the two
    official hosts, whichever source *domain* came from.
    """
    if normalize_feishu_domain(domain) not in ALLOWED_FEISHU_DOMAINS:
        return False, f"Feishu domain must be one of: {', '.join(ALLOWED_FEISHU_DOMAINS)}.", ""
    base = _base_url(domain)
    cache_key = (base, app_id, app_secret)
    now = time.monotonic()

    if not force_refresh:
        with _TOKEN_CACHE_LOCK:
            cached = _TOKEN_CACHE.get(cache_key)
        if cached is not None:
            cached_token, expires_at = cached
            if now < expires_at:
                return True, "", cached_token

    response = post_json(
        url=f"{base}/open-apis/auth/v3/tenant_access_token/internal",
        payload={"app_id": app_id, "app_secret": app_secret},
    )
    if not response.ok:
        safe_error = redact_token(response.error, app_secret)
        logger.warning("[feishu] tenant_access_token exception: %s", safe_error)
        return False, safe_error, ""

    code = response.data.get("code")
    token = str(response.data.get("tenant_access_token") or "").strip()
    if response.status_code != HTTPStatus.OK or not _is_feishu_success_code(code) or not token:
        raw_err = str(response.data.get("msg") or "") or extract_http_error(
            response.data, response.status_code, response.text
        )
        safe_error = redact_token(raw_err, app_secret)
        logger.warning("[feishu] tenant_access_token failed (code=%s): %s", code, safe_error)
        return False, safe_error or f"Feishu auth failed (code={code})", ""

    expire_seconds = float(response.data.get("expire") or 7200)
    ttl = max(60.0, expire_seconds - _TOKEN_SAFETY_MARGIN_SECONDS)
    with _TOKEN_CACHE_LOCK:
        _TOKEN_CACHE[cache_key] = (token, now + ttl)
    return True, "", token


def post_feishu_message(
    domain: str,
    chat_id: str,
    text: str,
    app_id: str,
    app_secret: str,
    *,
    title: str | None = None,
    use_card: bool = True,
) -> tuple[bool, str, str]:
    """Post a message or interactive card to a Feishu / Lark chat via App OpenAPI.

    Returns ``(ok, error_message, message_id)``.
    """
    ok, err, token = get_tenant_access_token(domain, app_id, app_secret)
    if not ok:
        return False, err, ""

    base = _base_url(domain)
    if use_card:
        msg_type = "interactive"
        content = json.dumps(build_interactive_card(title or "OpenSRE Report", text))
    else:
        msg_type = "text"
        content = json.dumps({"text": text})

    response = post_json(
        url=f"{base}/open-apis/im/v1/messages?receive_id_type=chat_id",
        payload={
            "receive_id": chat_id,
            "msg_type": msg_type,
            "content": content,
        },
        headers={"Authorization": f"Bearer {token}"},
    )
    if not response.ok:
        safe_error = redact_token(response.error, token)
        logger.warning("[feishu] post message exception: %s", safe_error)
        return False, safe_error, ""

    code = response.data.get("code")
    if response.status_code != HTTPStatus.OK or not _is_feishu_success_code(code):
        raw_err = str(response.data.get("msg") or "") or extract_http_error(
            response.data, response.status_code, response.text
        )
        safe_error = redact_token(raw_err, token)
        logger.warning("[feishu] post message failed (code=%s): %s", code, safe_error)
        return False, safe_error or f"Feishu message post failed (code={code})", ""

    data = response.data.get("data")
    message_id = str(data.get("message_id") or "") if isinstance(data, dict) else ""
    return True, "", message_id


def post_feishu_webhook(
    webhook_url: str,
    text: str,
    *,
    webhook_secret: str = "",
    title: str | None = None,
    use_card: bool = True,
) -> tuple[bool, str]:
    """Post a message or interactive card to a Feishu / Lark custom bot webhook.

    Returns ``(ok, error_message)``.
    """
    if use_card:
        payload: dict[str, Any] = {
            "msg_type": "interactive",
            "card": build_interactive_card(title or "OpenSRE Report", text),
        }
    else:
        payload = {
            "msg_type": "text",
            "content": {"text": text},
        }

    if webhook_secret:
        ts, sign = build_webhook_signature(webhook_secret)
        payload["timestamp"] = ts
        payload["sign"] = sign

    response = post_json(url=webhook_url, payload=payload)
    if not response.ok:
        safe_error = redact_token(redact_token(response.error, webhook_url), webhook_secret)
        logger.warning("[feishu] webhook post exception: %s", safe_error)
        return False, safe_error

    # Feishu v2 webhooks return {"code": 0, "msg": "success"} (or {"StatusCode": 0} on older bots).
    # Require an explicit 0 code so empty or non-JSON HTTP 200 responses cannot look sent.
    code = response.data.get("code")
    if code is None:
        code = response.data.get("StatusCode")
    if response.status_code != HTTPStatus.OK or not _is_feishu_success_code(code):
        raw_err = str(response.data.get("msg") or response.data.get("StatusMessage") or "")
        if not raw_err:
            raw_err = extract_http_error(response.data, response.status_code, response.text)
        safe_error = redact_token(redact_token(raw_err, webhook_url), webhook_secret)
        logger.warning("[feishu] webhook post failed (code=%s): %s", code, safe_error)
        return False, safe_error or f"Feishu webhook post failed (code={code})"

    return True, ""


def list_feishu_messages(
    domain: str,
    chat_id: str,
    app_id: str,
    app_secret: str,
    *,
    limit: int = 20,
    container_id_type: str = "chat",
) -> tuple[bool, str, list[dict[str, Any]]]:
    """Read recent messages from a Feishu / Lark chat or thread via App OpenAPI.

    ``container_id_type`` can be ``"chat"`` (for a group/P2P chat_id) or
    ``"thread"`` (for a thread_id). Returns ``(ok, error_message, items)``.
    """
    ok, err, token = get_tenant_access_token(domain, app_id, app_secret)
    if not ok:
        return False, err, []

    base = _base_url(domain)
    page_size = max(1, min(int(limit), 50))
    try:
        resp = httpx.get(
            f"{base}/open-apis/im/v1/messages",
            params={
                "container_id_type": container_id_type,
                "container_id": chat_id,
                "page_size": page_size,
                "sort_type": "ByCreateTimeDesc",
            },
            headers={"Authorization": f"Bearer {token}"},
            timeout=15.0,
        )
    except Exception as exc:
        safe_error = redact_token(str(exc), token)
        logger.warning("[feishu] list messages exception: %s", safe_error)
        return False, safe_error, []

    try:
        body = resp.json()
    except Exception:
        body = {}

    if not isinstance(body, dict):
        body = {}

    code = body.get("code")
    if resp.status_code != HTTPStatus.OK or not _is_feishu_success_code(code):
        raw_err = str(body.get("msg") or "") or extract_http_error(
            body, resp.status_code, resp.text
        )
        safe_error = redact_token(raw_err, token)
        logger.warning("[feishu] list messages failed (code=%s): %s", code, safe_error)
        return False, safe_error or f"Feishu list messages failed (code={code})", []

    data = body.get("data")
    raw_items = data.get("items") if isinstance(data, dict) else []
    items = (
        [item for item in raw_items if isinstance(item, dict)]
        if isinstance(raw_items, list)
        else []
    )
    return True, "", items
