"""Mattermost delivery helper - posts investigation findings via the REST API."""

from __future__ import annotations

import logging
from http import HTTPStatus
from typing import Any

from infrastructure.delivery.notifications.delivery_errors import extract_http_error
from infrastructure.delivery.notifications.delivery_transport import post_json
from infrastructure.delivery.notifications.redaction import redact_token

logger = logging.getLogger(__name__)


def _mattermost_auth_headers(auth_token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {auth_token}"}


def post_mattermost_message(
    server_url: str,
    channel_id: str,
    text: str,
    auth_token: str,
    attachments: list[dict[str, Any]] | None = None,
) -> tuple[bool, str, str]:
    """Call the Mattermost ``POST /api/v4/posts`` endpoint.

    ``channel_id`` must be the Mattermost channel id, not its display name —
    unlike Rocket.Chat's ``chat.postMessage``, Mattermost's post endpoint does
    not accept a ``#channel`` name.

    Returns True on success, False on expected failures.
    """
    logger.debug("[mattermost] post message params channel_id: %s", channel_id)
    payload: dict[str, Any] = {"channel_id": channel_id, "message": text}
    if attachments:
        payload["props"] = {"attachments": attachments}
    response = post_json(
        url=f"{server_url.rstrip('/')}/api/v4/posts",
        payload=payload,
        headers=_mattermost_auth_headers(auth_token),
    )
    if not response.ok:
        safe_error = redact_token(response.error, auth_token)
        logger.warning("[mattermost] post message exception: %s", safe_error)
        return False, safe_error, ""
    if response.status_code not in (HTTPStatus.OK, HTTPStatus.CREATED):
        error_message = extract_http_error(response.data, response.status_code, response.text)
        safe_error = redact_token(error_message, auth_token)
        logger.warning("[mattermost] post message failed: %s", safe_error)
        return False, safe_error, ""
    message_id = str(response.data.get("id") or "")
    return True, "", message_id


def post_mattermost_webhook(
    webhook_url: str,
    text: str,
    attachments: list[dict[str, Any]] | None = None,
) -> tuple[bool, str]:
    """Post to a Mattermost incoming webhook.

    Returns True on success, False on expected failures. The webhook URL
    embeds its token, so it is redacted from returned errors and logs. Unlike
    Rocket.Chat's webhook (which echoes ``{"success": true}``), Mattermost's
    incoming-webhook endpoint returns a plain-text ``ok`` body on success, so
    the only success signal is the HTTP status.
    """
    payload: dict[str, Any] = {"text": text}
    if attachments:
        payload["attachments"] = attachments
    response = post_json(url=webhook_url, payload=payload)
    if not response.ok:
        safe_error = redact_token(response.error, webhook_url)
        logger.warning("[mattermost] webhook post exception: %s", safe_error)
        return False, safe_error
    if response.status_code != HTTPStatus.OK:
        error_message = extract_http_error(response.data, response.status_code, response.text)
        safe_error = redact_token(error_message, webhook_url)
        logger.warning("[mattermost] webhook post failed: %s", safe_error)
        return False, safe_error
    return True, ""
