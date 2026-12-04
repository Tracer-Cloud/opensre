"""What Feishu / Lark needs before it is considered configured.

Feishu / Lark supports two authentication modes, and setup accepts either:
- **App mode** (``domain``, ``app_id``, ``app_secret``, plus optional
  ``default_chat_id``) — supports dynamic message delivery to any chat,
  reading thread/chat messages, and scheduled tasks.
- **Webhook mode** (``webhook_url``, plus optional ``webhook_secret``) —
  fixed-destination outbound delivery via a custom bot webhook.

Every individual field is optional here because only *one of the two paths*
needs to be complete; :func:`integrations.feishu.verifier.verify_feishu`
enforces that rule so setup and health checks stay aligned.

Like ``SLACK_WEBHOOK_URL`` and ``ROCKETCHAT_WEBHOOK_URL``, ``webhook_url``
embeds its secret token in the URL and stays store-only (no ``env_var``).
"""

from __future__ import annotations

from config.constants.feishu import (
    DEFAULT_FEISHU_DOMAIN,
    FEISHU_APP_ID_ENV,
    FEISHU_APP_SECRET_ENV,
    FEISHU_DEFAULT_CHAT_ID_ENV,
    FEISHU_DOMAIN_ENV,
    FEISHU_WEBHOOK_SECRET_ENV,
)
from integrations.feishu.verifier import verify_feishu
from integrations.setup_flow import IntegrationSetupSpec, SetupField

DOMAIN_FIELD = "domain"
APP_ID_FIELD = "app_id"
APP_SECRET_FIELD = "app_secret"
WEBHOOK_URL_FIELD = "webhook_url"
WEBHOOK_SECRET_FIELD = "webhook_secret"
DEFAULT_CHAT_ID_FIELD = "default_chat_id"

FEISHU_SETUP = IntegrationSetupSpec(
    service="feishu",
    fields=(
        SetupField(
            name=DOMAIN_FIELD,
            label="Feishu / Lark API domain",
            prompt=(
                f"Feishu / Lark domain (open.feishu.cn or open.larksuite.com, "
                f"default: {DEFAULT_FEISHU_DOMAIN})"
            ),
            env_var=FEISHU_DOMAIN_ENV,
            required=False,
        ),
        SetupField(
            name=APP_ID_FIELD,
            label="Feishu / Lark App ID",
            prompt="Feishu / Lark App ID (e.g. cli_xxx; blank for webhook-only)",
            env_var=FEISHU_APP_ID_ENV,
            required=False,
        ),
        SetupField(
            name=APP_SECRET_FIELD,
            label="Feishu / Lark App Secret",
            prompt="Feishu / Lark App Secret (blank for webhook-only)",
            env_var=FEISHU_APP_SECRET_ENV,
            required=False,
            secret=True,
        ),
        SetupField(
            name=WEBHOOK_URL_FIELD,
            label="Feishu / Lark custom bot webhook URL",
            prompt="Feishu / Lark custom bot webhook URL (blank for App setup)",
            # Store-only: the URL embeds its secret token, so it is not
            # mirrored to .env (like SLACK_WEBHOOK_URL).
            required=False,
            secret=True,
        ),
        SetupField(
            name=WEBHOOK_SECRET_FIELD,
            label="Feishu / Lark webhook signing secret",
            prompt="Feishu / Lark webhook HMAC signing secret (optional)",
            env_var=FEISHU_WEBHOOK_SECRET_ENV,
            required=False,
            secret=True,
        ),
        SetupField(
            name=DEFAULT_CHAT_ID_FIELD,
            label="Default chat ID",
            prompt="Default Feishu / Lark chat ID (e.g. oc_xxx, optional)",
            env_var=FEISHU_DEFAULT_CHAT_ID_ENV,
            required=False,
        ),
    ),
    verify=verify_feishu,
)

__all__ = [
    "APP_ID_FIELD",
    "APP_SECRET_FIELD",
    "DEFAULT_CHAT_ID_FIELD",
    "DOMAIN_FIELD",
    "FEISHU_SETUP",
    "WEBHOOK_SECRET_FIELD",
    "WEBHOOK_URL_FIELD",
]
