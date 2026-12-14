"""Per-turn Slack dispatch: admit gate, auth, thread seeding, timeout, reactions."""

from __future__ import annotations

import contextlib
import logging
import threading
import time

from config.constants.gateway import (
    CREDITS_DENIED_MESSAGE,
    NO_ACTIVE_TURN_MESSAGE,
    UNAUTHORIZED_MESSAGE,
    USER_STOP_MESSAGE,
)
from config.principal import StorageScope
from config.scope_context import bound_storage_scope
from core.agent_harness import SessionCore
from gateway.core.billing.turn_metering import bound_turn_metering
from gateway.core.middleware.active_turns import ActiveTurnRegistry, is_stop_command
from gateway.core.middleware.approvals import ApprovalBroker
from gateway.core.middleware.attention import GateDecision, ThreadAttentionGate
from gateway.core.middleware.conversation_locks import ConversationLockRegistry
from gateway.core.middleware.inbound_decision import apply_inbound_decision
from gateway.core.middleware.terminal_outcome import TerminalOutcomeArbiter
from gateway.core.storage import SessionResolver
from gateway.transports.slack.client import (
    SlackChannelNotFound,
    SlackMessagingClient,
    clear_turn_working,
    mark_turn_done,
    mark_turn_failed,
    mark_turn_working,
)
from gateway.transports.slack.delivery.integration_links import configured_service_ids
from gateway.transports.slack.delivery.turn_output import SlackTurnOutput
from gateway.transports.slack.processing.events import SlackInboundFile, SlackInboundMessage
from gateway.transports.slack.processing.principal import (
    PrincipalResolutionError,
    resolve_slack_scope,
)
from gateway.transports.slack.processing.security import (
    SlackInboundDecision,
    enforce_inbound_slack_message_security,
)
from gateway.transports.slack.processing.stop_requests import SlackStopRequest
from gateway.transports.slack.processing.thread_history import (
    seed_session_from_slack_thread,
    session_needs_thread_seed,
)
from gateway.transports.slack.settings import SlackGatewaySettings
from infrastructure.analytics.usage_context import UsageSurface, bound_usage_context
from infrastructure.turn_host.status_messages import turn_error_detail
from infrastructure.turn_host.turn_callback import TurnCallback
from integrations.messaging_security import MessagingPlatform


# Only an explicit 402 from the credit ledger posts this; UNCONFIGURED /
# UNAVAILABLE outcomes run the turn instead, so a misconfiguration or webapp
# outage never masquerades to users as "out of credits".
class SlackTurnDispatcher:
    """Runs authorized inbound Slack messages through the gateway agent callback."""

    def __init__(
        self,
        *,
        settings: SlackGatewaySettings,
        messaging: SlackMessagingClient,
        session_resolver: SessionResolver,
        handler: TurnCallback,
        logger: logging.Logger,
        bot_user_id: str = "",
        approvals: ApprovalBroker | None = None,
    ) -> None:
        self._settings = settings
        self._messaging = messaging
        self._session_resolver = session_resolver
        self._handler = handler
        self._logger = logger
        self._bot_user_id = bot_user_id
        # Shared with the interactivity listener. Turns do not prompt, but a
        # click on an older approval message still resolves through this broker.
        self._approvals = approvals if approvals is not None else ApprovalBroker()
        self._active_cancels = ActiveTurnRegistry()
        self._attention = ThreadAttentionGate()
        self._conversation_locks = ConversationLockRegistry()
        self._resolver_lock = threading.Lock()

    def stop(self, request: SlackStopRequest) -> None:
        """Stop the turn running in the conversation a stop button was pressed in.

        Call it off the turn executor, like the ``stop`` command: every worker
        may be busy, and the turn itself holds the conversation lock. The
        stopped turn clears its loading status, which is what ends Slack's
        "processing" agent session; with nothing running, clear it here.
        Only a sender a normal turn would authorize may stop one.
        """
        try:
            if not self._stop_authorized(
                team_id=request.team_id,
                user_id=request.user_id,
                channel_id=request.channel_id,
                text="stop",
            ):
                return
            if self._active_cancels.request_stop(request.conversation_key):
                self._logger.info(
                    "[slack-gateway] turn stopped from Slack user=%s channel=%s",
                    request.user_id,
                    request.channel_id,
                )
                return
            self._messaging.set_thread_status(
                channel=request.channel_id,
                thread_ts=request.thread_ts or request.message_ts,
                status="",
            )
            self._messaging.post_ephemeral(
                channel=request.channel_id,
                user=request.user_id,
                text=NO_ACTIVE_TURN_MESSAGE,
                thread_ts=request.thread_ts or None,
            )
        except Exception:
            self._logger.error("[slack-gateway] stop failed", exc_info=True)

    def dispatch(self, inbound: SlackInboundMessage) -> None:
        # /stop must not wait on the per-conversation turn lock.
        if is_stop_command(inbound.text):
            self._stop_from_message(inbound)
            return
        try:
            scope = resolve_slack_scope(team_id=inbound.team_id, user_id=inbound.user_id)
        except PrincipalResolutionError:
            # Without a known owner the turn would read or bill the wrong
            # principal's data, so it does not run.
            self._logger.error(
                "[slack-gateway] turn refused: unresolved principal channel=%s",
                inbound.channel_id,
                exc_info=True,
            )
            return
        acknowledged = False
        try:
            with bound_storage_scope(scope):
                if not self._admit(inbound, scope):
                    return
                # Acknowledge before the conversation lock and the session load:
                # a reply in a busy thread, or a session read from the shared
                # volume, would otherwise leave the user with no sign of life.
                try:
                    mark_turn_working(
                        self._messaging,
                        channel=inbound.channel_id,
                        timestamp=inbound.ts,
                    )
                except SlackChannelNotFound:
                    # No reply could reach this conversation, so running the
                    # turn would only spend the organization's credits.
                    self._logger.error(
                        "[slack-gateway] turn skipped: the bot token cannot see channel=%s; "
                        "check that the installed Slack app matches this workspace's token",
                        inbound.channel_id,
                    )
                    return
                acknowledged = True
                self._run_turn(inbound, scope)
        except Exception:
            self._logger.error("[slack-gateway] turn failed", exc_info=True)
            if acknowledged:
                mark_turn_failed(
                    self._messaging,
                    channel=inbound.channel_id,
                    timestamp=inbound.ts,
                )

    def _stop_from_message(self, inbound: SlackInboundMessage) -> None:
        """Honour a ``stop`` message from a sender a normal turn would authorize.

        An un-tagged reply counts only in a thread the bot already joined, and
        draws no reply when nothing is running there: "cancel the meeting"
        between people must not get an answer from the bot.
        """
        try:
            if not self._stop_authorized(
                team_id=inbound.team_id,
                user_id=inbound.user_id,
                channel_id=inbound.channel_id,
                text=inbound.text,
                joined_conversation_key=None if inbound.addressed else inbound.conversation_key,
            ):
                return
            if (
                not self._active_cancels.request_stop(inbound.conversation_key)
                and inbound.addressed
            ):
                self._post(inbound, NO_ACTIVE_TURN_MESSAGE)
        except Exception:
            self._logger.error("[slack-gateway] stop failed", exc_info=True)

    def _stop_authorized(
        self,
        *,
        team_id: str,
        user_id: str,
        channel_id: str,
        text: str,
        joined_conversation_key: str | None = None,
    ) -> bool:
        """Whether this sender may stop a turn here, by the same check a turn runs.

        ``joined_conversation_key`` is set for a message that did not address
        the bot; it then counts only in a conversation the bot already joined.
        """
        try:
            scope = resolve_slack_scope(team_id=team_id, user_id=user_id)
        except PrincipalResolutionError:
            self._logger.error(
                "[slack-gateway] stop refused: unresolved principal channel=%s",
                channel_id,
                exc_info=True,
            )
            return False
        with bound_storage_scope(scope):
            if joined_conversation_key is not None and not self._session_resolver.has_conversation(
                conversation_key=joined_conversation_key,
                principal=scope.principal,
            ):
                return False
            decision = enforce_inbound_slack_message_security(
                user_id=user_id,
                channel_id=channel_id,
                text=text,
                env_allowed_user_ids=self._settings.allowed_user_ids,
                allow_open_workspace=self._settings.allow_open_workspace,
            )
        if not decision.allowed:
            self._logger.info(
                "[slack-gateway] stop from unauthorized user=%s channel=%s ignored",
                user_id,
                channel_id,
            )
        return decision.allowed

    def _admit(self, inbound: SlackInboundMessage, scope: StorageScope) -> bool:
        """Layered gate: decide whether this inbound message runs a turn at all.

        Mentions and DMs always run (and open/refresh the thread's attention
        window). An un-tagged thread reply runs only when every free check
        passes: the bot already joined the thread (bindings store), the
        attention window from the last mention is still open, and the reply is
        for the bot — either the thread is a 1:1 conversation with the bot
        (one human speaker → every reply engages, DM-style) or the
        deterministic address check matches. Human-to-human traffic in
        multi-user threads passes through silently.
        """
        if inbound.addressed:
            self._attention.note_addressed_turn(inbound.conversation_key, user_id=inbound.user_id)
            return True
        # Layer 1: only threads the bot already joined; never channel chatter.
        if not self._session_resolver.has_conversation(
            conversation_key=inbound.conversation_key,
            principal=scope.principal,
        ):
            return False
        if not self._bot_user_id:
            # Without our own id we can neither dedup mention copies nor run
            # the address check safely: require explicit mentions.
            return False
        if f"<@{self._bot_user_id}>" in inbound.text:
            # When both app_mention and message.channels are subscribed, a
            # mention arrives twice; drop the plain-message copy.
            return False
        # Layers 2-3: attention window + address check + unprompted rate limit.
        # 1:1 threads (one human + the bot) engage every reply, DM-style.
        decision = self._attention.decide(
            conversation_key=inbound.conversation_key,
            text=inbound.text,
            user_id=inbound.user_id,
            bot_user_id=self._bot_user_id,
        )
        if decision is GateDecision.RATE_LIMITED:
            # Heard, but over the unprompted budget: acknowledge, don't reply.
            with contextlib.suppress(SlackChannelNotFound):
                self._messaging.add_reaction(
                    channel=inbound.channel_id, timestamp=inbound.ts, emoji="eyes"
                )
            self._logger.info(
                "[slack-gateway] unprompted reply rate-limited channel=%s thread_ts=%s",
                inbound.channel_id,
                inbound.thread_ts,
            )
            return False
        if decision is not GateDecision.ENGAGE:
            return False
        self._logger.info(
            "[slack-gateway] engaging un-tagged thread reply channel=%s thread_ts=%s",
            inbound.channel_id,
            inbound.thread_ts,
        )
        return True

    def _post(self, inbound: SlackInboundMessage, text: str) -> None:
        self._messaging.post_message(
            channel=inbound.channel_id,
            text=text,
            thread_ts=inbound.thread_ts,
        )

    def _apply_inbound_decision(
        self,
        inbound: SlackInboundMessage,
        decision: SlackInboundDecision,
        scope: StorageScope,
    ) -> SessionCore | None:
        """Apply auth decision side effects. Return a session to run, or None to stop."""
        if not inbound.addressed and (not decision.allowed or decision.reply_text):
            # An un-tagged reply the bot chose to answer must never turn into
            # denial/help/pairing chatter in a human conversation: anything but
            # a clean authorized turn stays silent. Commands require a mention.
            return None

        def _send(text: str) -> None:
            self._post(inbound, text)

        return apply_inbound_decision(
            decision,
            platform=MessagingPlatform.SLACK.value,
            resolver=self._session_resolver,
            scope=scope,
            conversation_key=inbound.conversation_key,
            chat_id=inbound.channel_id,
            text=inbound.text,
            send=_send,
            unauthorized_reply=UNAUTHORIZED_MESSAGE,
            resolver_lock=self._resolver_lock,
        )

    def _run_turn(self, inbound: SlackInboundMessage, scope: StorageScope) -> None:
        with self._conversation_locks.hold(inbound.conversation_key):
            decision = enforce_inbound_slack_message_security(
                user_id=inbound.user_id,
                channel_id=inbound.channel_id,
                text=inbound.text,
                env_allowed_user_ids=self._settings.allowed_user_ids,
                allow_open_workspace=self._settings.allow_open_workspace,
            )
            session = self._apply_inbound_decision(inbound, decision, scope)
            if session is None:
                clear_turn_working(
                    self._messaging,
                    channel=inbound.channel_id,
                    timestamp=inbound.ts,
                )
                return

            # Never log message bodies — audit hashes live in messaging_security.
            # ts vs thread_ts distinguishes a new mention (ts == thread_ts) from a
            # threaded reply — key to diagnosing session continuity.
            is_reply = inbound.thread_ts != inbound.ts
            self._logger.info(
                "inbound platform=slack user=%s channel=%s thread_ts=%s reply=%s "
                "session=%s chars=%d",
                inbound.user_id,
                inbound.channel_id,
                inbound.thread_ts,
                is_reply,
                session.session_id[:8],
                len(inbound.text),
            )
            # Continuity + availability diagnostics: prior-message count shows
            # whether "yes"-style follow-ups kept context; the slack flag shows
            # whether the Slack teammate tools will be offered this turn.
            resolved = getattr(session, "resolved_integrations_cache", None) or {}
            prior_msgs = len(getattr(session, "cli_agent_messages", []) or [])
            self._logger.info(
                "turn setup platform=slack prior_msgs=%d slack_resolved=%s",
                prior_msgs,
                "slack" in resolved,
            )
            turn_started = time.monotonic()
            # No approval prompts in Slack for now. Button waits stalled the
            # turn until the timeout and posted extra replies in the thread.
            output = SlackTurnOutput(
                client=self._messaging,
                channel_id=inbound.channel_id,
                thread_ts=inbound.thread_ts,
                update_interval_seconds=self._settings.status_update_interval_seconds,
                tool_hooks=None,
                user_text=inbound.text,
                configured_services=lambda: configured_service_ids(session),
            )
            terminal = TerminalOutcomeArbiter()
            output.turn_cancel = terminal.cancel_event

            def _on_turn_timeout() -> None:
                self._logger.warning(
                    "[slack-gateway] turn TIMED OUT after %.0fs channel=%s session=%s",
                    self._settings.turn_timeout_seconds,
                    inbound.channel_id,
                    session.session_id[:8],
                )
                # A timeout is not an answer. Posting it under the mention
                # looks like the result and blocks the real reply.
                try:
                    output.abandon()
                except Exception:
                    self._logger.debug("[slack-gateway] timeout abandon failed", exc_info=True)
                mark_turn_failed(
                    self._messaging,
                    channel=inbound.channel_id,
                    timestamp=inbound.ts,
                )

            def _on_user_stop() -> None:
                if not terminal.claim():
                    return
                try:
                    output.finalize(USER_STOP_MESSAGE)
                except Exception:
                    self._logger.debug("[slack-gateway] user-stop finalize failed", exc_info=True)
                mark_turn_failed(
                    self._messaging,
                    channel=inbound.channel_id,
                    timestamp=inbound.ts,
                )

            def _on_credit_denied() -> None:
                self._logger.info(
                    "[slack-gateway] turn denied: out of credits channel=%s",
                    inbound.channel_id,
                )
                if not terminal.claim():
                    return
                try:
                    output.finalize(CREDITS_DENIED_MESSAGE)
                except Exception:
                    self._logger.debug(
                        "[slack-gateway] credits-denied finalize failed", exc_info=True
                    )
                mark_turn_failed(
                    self._messaging,
                    channel=inbound.channel_id,
                    timestamp=inbound.ts,
                )

            with terminal.timeout_after(self._settings.turn_timeout_seconds, _on_turn_timeout):
                try:
                    # Slack thread is the continuity source only when the
                    # gateway session is empty (redeploy / ephemeral disk).
                    # If prior turns already live in-session, skip the fetch —
                    # re-scanning the whole thread on every reply re-invokes
                    # the agent against rebuilt history for no benefit.
                    if session_needs_thread_seed(
                        inbound.text,
                        is_reply=is_reply,
                        has_session_history=prior_msgs > 0,
                    ):
                        seeded = seed_session_from_slack_thread(
                            session,
                            channel_id=inbound.channel_id,
                            thread_ts=inbound.thread_ts,
                            exclude_ts=inbound.ts,
                            bot_user_id=self._bot_user_id,
                        )
                        if seeded:
                            self._logger.info(
                                "seeded session history from Slack thread msgs=%d",
                                seeded,
                            )
                    agent_text = _agent_text_with_slack_context(inbound)
                    if inbound.files and (
                        files_context := _slack_files_context(inbound.files, self._logger)
                    ):
                        agent_text = f"{agent_text}\n\n{files_context}"
                    with (
                        self._active_cancels.track(
                            inbound.conversation_key,
                            terminal.cancel_event,
                            on_user_stop=_on_user_stop,
                        ),
                        bound_usage_context(
                            surface=UsageSurface.SLACK,
                            session_id=session.session_id,
                            user_id=inbound.user_id or None,
                            organization_id=scope.principal.id,
                            slack_user_id=inbound.user_id or None,
                            slack_team_id=inbound.team_id or None,
                        ),
                        bound_turn_metering(
                            organization_id=scope.principal.id,
                            reason="slack_turn",
                            idempotency_key=(
                                f"{UsageSurface.SLACK.value}:{inbound.team_id}"
                                f":{inbound.channel_id}:{inbound.ts}"
                            ),
                            on_denied=_on_credit_denied,
                        ),
                    ):
                        self._handler(agent_text, session, output, self._logger)
                except Exception as exc:
                    self._logger.exception(
                        "[slack-gateway] turn ERRORED after %.1fs channel=%s session=%s",
                        time.monotonic() - turn_started,
                        inbound.channel_id,
                        session.session_id[:8],
                    )
                    # Replace the "Digging in…" placeholder with a visible error —
                    # otherwise a raised turn is indistinguishable from one still
                    # running (only the ✗ reaction changes). Skip if the timeout
                    # already owns the outcome.
                    if terminal.claim():
                        try:
                            output.render_error(turn_error_detail(exc))
                        except Exception:
                            self._logger.debug(
                                "[slack-gateway] error finalize failed", exc_info=True
                            )
                        mark_turn_failed(
                            self._messaging,
                            channel=inbound.channel_id,
                            timestamp=inbound.ts,
                        )
                    raise
            if terminal.claim():
                self._logger.info(
                    "[slack-gateway] turn done in %.1fs channel=%s session=%s",
                    time.monotonic() - turn_started,
                    inbound.channel_id,
                    session.session_id[:8],
                )
                mark_turn_done(
                    self._messaging,
                    channel=inbound.channel_id,
                    timestamp=inbound.ts,
                )


def _slack_files_context(files: tuple[SlackInboundFile, ...], logger: logging.Logger) -> str:
    """Download shared files and render them as text for the turn prompt.

    Returns an empty string when the bot token is unavailable (metering-style
    fail-safe — a missing token drops attachments rather than failing the turn).
    """
    from gateway.transports.slack.processing.attachments import build_files_context
    from integrations.slack import resolve_bot_token

    target, detail = resolve_bot_token()
    if target is None:
        logger.info("[slack-gateway] skipping %d file(s): %s", len(files), detail)
        return ""
    return build_files_context(files, target.bot_token)


def _agent_text_with_slack_context(inbound: SlackInboundMessage) -> str:
    """Prefix inbound text with the channel id + speaker for teammate targeting.

    Short metadata line only; do not list tools. Omit thread ts so channel
    reads stay channel-wide (including it would collapse history to one
    thread). Reply posting and session seeding already target the triggering
    thread. The speaker is included as a
    Slack mention token so multi-user threads stay attributable ("what is my
    name?" must resolve to the asker, not whoever spoke earlier); echoed back
    it renders as @name in Slack.
    """
    speaker = f" user=<@{inbound.user_id}>" if inbound.user_id else ""
    return f"[Slack channel_id={inbound.channel_id}{speaker}]\n{inbound.text}"
