"""Mattermost environment variable names.

``MATTERMOST_WEBHOOK_URL`` stays store/env only (never mirrored to the keyring
or credentials file) because the webhook URL embeds its own secret, matching
``SLACK_WEBHOOK_URL``.
"""

from __future__ import annotations

MATTERMOST_SERVER_URL_ENV = "MATTERMOST_SERVER_URL"
MATTERMOST_AUTH_TOKEN_ENV = "MATTERMOST_AUTH_TOKEN"
MATTERMOST_DEFAULT_CHANNEL_ENV = "MATTERMOST_DEFAULT_CHANNEL"
MATTERMOST_WEBHOOK_URL_ENV = "MATTERMOST_WEBHOOK_URL"

__all__ = [
    "MATTERMOST_AUTH_TOKEN_ENV",
    "MATTERMOST_DEFAULT_CHANNEL_ENV",
    "MATTERMOST_SERVER_URL_ENV",
    "MATTERMOST_WEBHOOK_URL_ENV",
]
