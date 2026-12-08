"""Mattermost integration verifier — REST ``/api/v4/users/me`` probe."""

from __future__ import annotations

from http import HTTPStatus
from typing import Any

import httpx

from infrastructure.delivery.notifications.redaction import redact_token
from integrations.verification import register_verifier, result

_INCOMING_WEBHOOK_ERROR_ID_PREFIX = "web.incoming_webhook."


def _verify_webhook(source: str, webhook_url: str) -> dict[str, str]:
    """Non-delivering reachability probe for an incoming webhook.

    Deliberately uses ``POST`` with an empty JSON body, not ``GET``:
    Mattermost's incoming-webhook route does not validate the webhook id at
    all for ``GET`` — it returns 200 for any id, real or fabricated, so a
    GET-based probe (confirmed empirically against a live server) would
    report every webhook URL "reachable" regardless of whether it exists,
    catching nothing. ``POST`` *does* validate the id: an invalid id 404s
    before the payload is even inspected, while a valid id 400s on the
    missing ``text`` field. Neither outcome creates a real post — the empty
    body fails Mattermost's payload validation before a message would be
    created (confirmed by channel post count being unchanged after probing).

    A bare HTTP 400 is not enough on its own: a proxy, a wrong route, or any
    non-Mattermost endpoint can return 400 for an empty JSON POST for its own
    reasons, which would report "passed" for a URL that isn't a Mattermost
    webhook at all — confirmed by simulating exactly that against a generic
    server. Mattermost's real rejection body always carries a namespaced
    error id (``web.incoming_webhook.general.app_error`` for a missing
    ``text`` field, ``web.incoming_webhook.decode.app_error`` for malformed
    JSON — confirmed against a live server), so the probe also checks for
    that id prefix rather than trusting the status code alone.
    """
    try:
        response = httpx.post(webhook_url, json={}, timeout=10, follow_redirects=False)
    except Exception as exc:
        safe_exc = redact_token(str(exc), webhook_url)
        return result("mattermost", source, "failed", f"Mattermost webhook unreachable: {safe_exc}")

    if response.status_code == HTTPStatus.NOT_FOUND:
        return result(
            "mattermost",
            source,
            "failed",
            "Mattermost webhook returned 404; the URL looks invalid.",
        )
    if response.status_code == HTTPStatus.BAD_REQUEST:
        try:
            error_id = str(response.json().get("id", ""))
        except Exception:
            error_id = ""
        if error_id.startswith(_INCOMING_WEBHOOK_ERROR_ID_PREFIX):
            return result(
                "mattermost",
                source,
                "passed",
                "Mattermost webhook endpoint reachable (HTTP 400 rejecting a "
                "deliberately empty payload) using a non-delivering probe.",
            )
        return result(
            "mattermost",
            source,
            "failed",
            "Mattermost webhook probe got HTTP 400, but the response doesn't look "
            "like a Mattermost incoming webhook (missing the expected "
            f"'{_INCOMING_WEBHOOK_ERROR_ID_PREFIX}*' error id) — the URL may point at "
            "the wrong server or route.",
        )
    return result(
        "mattermost",
        source,
        "failed",
        f"Mattermost webhook probe returned unexpected HTTP {response.status_code}.",
    )


@register_verifier("mattermost")
def verify_mattermost(source: str, config: dict[str, Any]) -> dict[str, str]:
    server_url = str(config.get("server_url", "")).strip().rstrip("/")
    auth_token = str(config.get("auth_token", "")).strip()
    webhook_url = str(config.get("webhook_url", "")).strip()

    if not (auth_token and server_url):
        if webhook_url:
            return _verify_webhook(source, webhook_url)
        if not server_url:
            return result("mattermost", source, "missing", "Missing server_url.")
        return result("mattermost", source, "missing", "Missing auth_token.")

    try:
        response = httpx.get(
            f"{server_url}/api/v4/users/me",
            headers={"Authorization": f"Bearer {auth_token}"},
            timeout=10,
        )
    except Exception as exc:
        return result("mattermost", source, "failed", f"Mattermost API check failed: {exc}")

    if response.status_code == HTTPStatus.UNAUTHORIZED:
        return result(
            "mattermost",
            source,
            "failed",
            "Mattermost auth failed: auth_token is invalid or expired.",
        )
    if response.status_code != HTTPStatus.OK:
        return result(
            "mattermost",
            source,
            "failed",
            f"Mattermost API check failed: HTTP {response.status_code}.",
        )

    try:
        payload = response.json()
    except Exception:
        return result(
            "mattermost",
            source,
            "failed",
            "Mattermost API check returned a non-JSON response.",
        )
    if not isinstance(payload, dict):
        return result("mattermost", source, "failed", "Mattermost API check returned invalid JSON.")
    username = str(payload.get("username", "")).strip()

    # ``config.get(..., "")`` is not enough: a stored-but-unconfigured
    # ``default_channel`` comes through as the key present with value
    # ``None`` (MattermostConfig.default_channel: str | None = None), not the
    # key missing — and ``str(None)`` is the truthy string "None", which would
    # silently defeat this check. ``or ""`` normalizes both "missing" and
    # "present but None" the same way, matching every other read of
    # default_channel in this module (credentials.py, the send-message tool's
    # resolve_target, mattermost_channel.py).
    default_channel = str(config.get("default_channel") or "").strip()
    if not default_channel:
        # Auth is genuinely valid, but every unattended delivery path
        # (investigation reports, watchdog alarms, background-RCA
        # notifications) requires a channel once token credentials are
        # configured — see the "token-first, never a silent webhook
        # fallback" rule in delivery.py/credentials.py. A configured webhook
        # does not rescue this: token credentials without a channel refuse
        # delivery rather than silently using the webhook. Reporting
        # "passed" here would let the integration look healthy while every
        # automatic delivery fails.
        return result(
            "mattermost",
            source,
            "missing",
            f"Connected to Mattermost as @{username or 'unknown'}, but no default_channel "
            "is configured. Investigation reports, watchdog alarms, and background "
            "notifications need one — set MATTERMOST_DEFAULT_CHANNEL or re-run setup. "
            "(mattermost_send_message can still target an explicit channel per call.)",
        )

    return result(
        "mattermost",
        source,
        "passed",
        f"Connected to Mattermost as @{username or 'unknown'}.",
    )
