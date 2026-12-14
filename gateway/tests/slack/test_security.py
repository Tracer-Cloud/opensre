from __future__ import annotations

import time
from unittest.mock import patch

import pytest

from config.constants.gateway import PAIRING_CHAT_REFUSED_MESSAGE
from gateway.core.middleware.identity_policy import persist_policy_if_needed
from gateway.transports.slack.processing.security import (
    SlackInboundDecision,
    enforce_inbound_slack_message_security,
)
from integrations.messaging_security import MessagingIdentityPolicy, hash_pairing_code

_SECURITY = "gateway.transports.slack.processing.security"


@pytest.fixture
def mock_integration_store():
    with (
        patch("gateway.core.middleware.identity_policy.get_integration", return_value=None),
        patch("gateway.core.middleware.identity_policy.upsert_instance") as upsert,
    ):
        yield upsert


@pytest.mark.usefixtures("mock_integration_store")
def test_allowlisted_user_is_authorized() -> None:
    decision = enforce_inbound_slack_message_security(
        user_id="U111",
        channel_id="C222",
        text="check disk usage",
        env_allowed_user_ids=["U111", "U999"],
    )
    assert decision.allowed is True


@pytest.mark.usefixtures("mock_integration_store")
def test_unlisted_user_is_denied() -> None:
    decision = enforce_inbound_slack_message_security(
        user_id="U666",
        channel_id="C222",
        text="check disk usage",
        env_allowed_user_ids=["U111"],
    )
    assert decision.allowed is False
    # Denial reasons stay in the audit log; the channel reply carries nothing.
    assert decision.reply_text == ""


@pytest.mark.usefixtures("mock_integration_store")
def test_empty_allowlist_denied_without_open_flag() -> None:
    decision = enforce_inbound_slack_message_security(
        user_id="Uanybody",
        channel_id="C222",
        text="hello",
        env_allowed_user_ids=[],
        allow_open_workspace=False,
    )
    assert decision.allowed is False
    assert decision.reply_text == ""


@pytest.mark.usefixtures("mock_integration_store")
def test_empty_allowlist_open_when_explicitly_enabled() -> None:
    decision = enforce_inbound_slack_message_security(
        user_id="Uanybody",
        channel_id="C222",
        text="hello",
        env_allowed_user_ids=[],
        allow_open_workspace=True,
    )
    assert decision.allowed is True


@pytest.mark.usefixtures("mock_integration_store")
def test_help_is_not_agent_turn() -> None:
    decision = enforce_inbound_slack_message_security(
        user_id="U111",
        channel_id="C222",
        text="/help",
        env_allowed_user_ids=["U111"],
    )
    assert decision.allowed is False
    assert "OpenSRE Slack gateway" in decision.reply_text


def _pending_pairing(code: str, **fields: object) -> MessagingIdentityPolicy:
    return MessagingIdentityPolicy(
        pairing_secret_hash=hash_pairing_code(code),
        pairing_created_at=time.time(),
        **fields,  # type: ignore[arg-type]
    )


def test_pair_stores_only_pairing_state_never_the_env_allowlist(mock_integration_store) -> None:
    """A /pair must not freeze SLACK_ALLOWED_USERS or a forced inbound_enabled into the store."""
    stored = _pending_pairing("GOOD12", inbound_enabled=False)

    def _pair(user_id: str, code: str) -> SlackInboundDecision:
        with patch(f"{_SECURITY}.load_identity_policy", return_value=(None, stored)):
            return enforce_inbound_slack_message_security(
                user_id=user_id,
                channel_id="C222",
                text=f"/pair {code}",
                env_allowed_user_ids=["U_ENV"],
            )

    failed = _pair("U666", "WRONG1")
    assert failed.updated_policy is not None
    assert failed.updated_policy.pairing_attempts == 1
    assert failed.updated_policy.allowed_user_ids == []
    assert failed.updated_policy.inbound_enabled is False

    paired = _pair("U111", "GOOD12")
    assert paired.updated_policy is not None
    assert paired.updated_policy.allowed_user_ids == ["U111"]
    assert paired.updated_policy.inbound_enabled is False
    # The loaded policy itself is never mutated, and the write carries only pairing fields.
    assert stored.allowed_user_ids == [] and stored.pairing_attempts == 0
    persist_policy_if_needed("slack", paired)
    saved = mock_integration_store.call_args.args[1]["credentials"]["identity_policy"]
    assert saved["allowed_user_ids"] == ["U111"]
    assert saved["inbound_enabled"] is False


def test_pair_without_a_pending_code_stores_nothing(mock_integration_store) -> None:
    decision = enforce_inbound_slack_message_security(
        user_id="U666",
        channel_id="C222",
        text="/pair GUESS1",
        env_allowed_user_ids=["U111"],
    )

    assert decision.persist_policy is False
    persist_policy_if_needed("slack", decision)
    mock_integration_store.assert_not_called()


@pytest.mark.usefixtures("mock_integration_store")
def test_pairing_code_cannot_open_a_channel_outside_the_allow_list() -> None:
    stored = _pending_pairing("GOOD12", inbound_enabled=True, allowed_chat_ids=["C_OK"])
    with patch(f"{_SECURITY}.load_identity_policy", return_value=(None, stored)):
        decision = enforce_inbound_slack_message_security(
            user_id="U111",
            channel_id="C_OTHER",
            text="/pair GOOD12",
            env_allowed_user_ids=[],
        )

    assert decision.allowed is False
    assert decision.reply_text == PAIRING_CHAT_REFUSED_MESSAGE
    # Refused before the code is checked: no attempt is burned, nothing is stored.
    assert decision.persist_policy is False


@pytest.mark.usefixtures("mock_integration_store")
def test_unauthorized_user_cannot_rotate_session() -> None:
    decision = enforce_inbound_slack_message_security(
        user_id="U666",
        channel_id="C222",
        text="/new",
        env_allowed_user_ids=["U111"],
    )
    assert decision.allowed is False
    assert decision.reply_text != "__ROTATE_SESSION__"


@pytest.mark.usefixtures("mock_integration_store")
def test_authorized_user_can_rotate_session() -> None:
    decision = enforce_inbound_slack_message_security(
        user_id="U111",
        channel_id="C222",
        text="/new",
        env_allowed_user_ids=["U111"],
    )
    assert decision.allowed is True
    assert decision.reply_text == "__ROTATE_SESSION__"
