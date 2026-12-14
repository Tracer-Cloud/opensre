"""Transport-neutral approval gate for write tools in gateway turns.

Tools registered with ``requires_approval=True`` declare a human-in-the-loop
contract that the CLI honours with a ``Proceed? [Y/n]`` prompt. Chat gateways
honour it by posting Approve / Deny buttons and blocking the tool call until an
authorized member clicks or the request expires.

This module holds the parts that do not depend on a chat transport: the broker
that connects a click to the waiting tool call, the button identifiers, and the
harness hooks. Each transport supplies its own :class:`ApprovalPrompter` — Block
Kit in ``gateway.transports.slack.delivery.approvals``, message components in
``gateway.transports.discord.approvals``, inline keyboard in
``gateway.transports.telegram.approvals``.
"""

from __future__ import annotations

import json
import threading
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

from config.constants.tooling import ToolBlockedBy
from core.tool import BeforeToolCallResult, ToolExecutionHooks, ToolExecutionRequest
from gateway.core.storage.security_audit import audit_security_action

APPROVE_ACTION_ID = "opensre_approval_approve"
DENY_ACTION_ID = "opensre_approval_deny"

# Never let one approval outlive the turn timeout (240s default): a prompt
# nobody answers should resolve to deny while the turn can still say so.
MAX_APPROVAL_WAIT_SECONDS = 180.0
# Longest argument preview rendered into an approval prompt.
ARGS_PREVIEW_LIMIT = 400


@dataclass
class _PendingApproval:
    event: threading.Event = field(default_factory=threading.Event)
    approved: bool = False
    decided_by: str = ""
    platform: str = ""
    chat_id: str = ""
    requester_id: str = ""

    def refuses(self, *, approved: bool, decided_by: str, chat_id: str | None) -> bool:
        """Whether a decision must not count for this approval.

        An empty ``decided_by`` is the gateway's own denial (shutdown) and may
        only deny. A member's decision counts only from the requester, in the
        chat the prompt was posted in, when the approval is bound to them.
        """
        if not decided_by:
            return approved
        if self.requester_id and decided_by != self.requester_id:
            return True
        return bool(self.chat_id) and chat_id != self.chat_id


class ApprovalBroker:
    """Thread-safe registry connecting button clicks to waiting tool calls."""

    def __init__(self) -> None:
        self._pending: dict[str, _PendingApproval] = {}
        self._lock = threading.Lock()
        self._closed = False

    def create(
        self,
        *,
        platform: str | None = None,
        chat_id: str | None = None,
        requester_id: str | None = None,
    ) -> str:
        """Register a pending approval bound to the requester and the chat it is asked in."""
        approval_id = uuid.uuid4().hex
        with self._lock:
            self._pending[approval_id] = _PendingApproval(
                platform=platform or "",
                chat_id=chat_id or "",
                requester_id=requester_id or "",
            )
        audit_security_action(
            action="approval.create",
            platform=platform,
            actor_id=requester_id,
            chat_id=chat_id,
            resource_type="approval",
            resource_id=approval_id,
            outcome="pending",
        )
        return approval_id

    def resolve(
        self,
        approval_id: str,
        *,
        approved: bool,
        decided_by: str,
        chat_id: str | None = None,
    ) -> bool:
        """Deliver a decision made in ``chat_id``.

        False when the approval is unknown, expired or already decided, or when
        the decision comes from someone other than the requester or from
        another chat; a refused decision leaves the approval pending.
        """
        with self._lock:
            pending = self._pending.get(approval_id)
            if pending is None or pending.event.is_set():
                return False
            refused = pending.refuses(approved=approved, decided_by=decided_by, chat_id=chat_id)
            if not refused:
                pending.approved = approved
                pending.decided_by = decided_by
                pending.event.set()
            platform = pending.platform
            bound_chat_id = pending.chat_id
        audit_security_action(
            action="approval.refuse" if refused else "approval.resolve",
            platform=platform or None,
            chat_id=(chat_id if refused else bound_chat_id) or None,
            actor_id=decided_by,
            resource_type="approval",
            resource_id=approval_id,
            outcome="refused" if refused else "approved" if approved else "denied",
        )
        return not refused

    def wait(self, approval_id: str, *, timeout: float) -> tuple[bool, str]:
        """Block for a decision; expiry counts as deny. Returns (approved, decided_by)."""
        with self._lock:
            pending = self._pending.get(approval_id)
            closed = self._closed
        if pending is None:
            return (False, "")
        # A closed broker can never receive a decision, so blocking would only
        # hold this thread for the full timeout. Poll once instead: an approval
        # ``close`` already denied reports that denial, and one created after it
        # expires immediately.
        decided = pending.event.wait(0 if closed else timeout)
        with self._lock:
            self._pending.pop(approval_id, None)
        if not decided:
            audit_security_action(
                action="approval.expire",
                platform=pending.platform or None,
                chat_id=pending.chat_id or None,
                resource_type="approval",
                resource_id=approval_id,
                outcome="denied",
            )
            return (False, "")
        return (pending.approved, pending.decided_by)

    def close(self) -> int:
        """Deny every outstanding approval and refuse new ones; returns how many were pending.

        Shutdown hook. Once a transport stops polling, no click or reply can
        reach :meth:`resolve` any more, so a waiter would hold its executor
        thread until ``MAX_APPROVAL_WAIT_SECONDS``. Denying returns those turns
        to the loop at once, in time to post the outcome they owe the chat.
        """
        with self._lock:
            self._closed = True
            approval_ids = list(self._pending)
        return sum(
            self.resolve(approval_id, approved=False, decided_by="") for approval_id in approval_ids
        )


class ApprovalPrompter(Protocol):
    """Asks one conversation for approval and reports the decision."""

    def request(
        self,
        *,
        tool_name: str,
        reason: str,
        arguments: Mapping[str, Any],
        expiry_seconds: float,
    ) -> tuple[bool, str]:
        """Return (approved, id of the member who decided; empty when expired)."""


def approval_tool_hooks(prompter: ApprovalPrompter) -> ToolExecutionHooks:
    """Tool hooks enforcing ``requires_approval`` through chat buttons."""

    def before_tool_call(request: ToolExecutionRequest) -> BeforeToolCallResult | None:
        tool = request.tool
        if not bool(getattr(tool, "requires_approval", False)):
            return None
        approved, decided_by = prompter.request(
            tool_name=request.tool_call.name,
            reason=str(getattr(tool, "approval_reason", "") or ""),
            arguments=request.arguments,
            expiry_seconds=float(getattr(tool, "approval_expiry_seconds", 300)),
        )
        if approved:
            return BeforeToolCallResult(approved=True)
        who = f"<@{decided_by}>" if decided_by else "nobody (request expired)"
        return BeforeToolCallResult(
            blocked=True,
            reason=(
                f"The user denied approval for {request.tool_call.name} "
                f"(decision by {who}). Do not retry; tell the user what you "
                "wanted to do and why."
            ),
            metadata={ToolBlockedBy.APPROVAL_DECLINED: True},
        )

    return ToolExecutionHooks(before_tool_call=before_tool_call)


def arguments_preview(arguments: Mapping[str, Any]) -> str:
    """Render tool arguments for a chat approval prompt.

    Approval prompts land in multi-member channels (Buzz rooms, Slack
    channels, Discord). Values must be redacted before serialization so a
    bystander cannot read credentials, tokens, or other secrets that the
    tool call carried — even when only the requester can click/reply to
    approve.
    """
    if not arguments:
        return ""
    # Key-name redaction first (api_key, token, password, …), then pattern
    # scrub on the serialized form for secrets that ride under neutral keys.
    from gateway.core.attachments.inline import scrub_secrets
    from infrastructure.observability.trace.redaction import redact_sensitive

    safe = redact_sensitive(dict(arguments))
    try:
        preview = json.dumps(safe, ensure_ascii=False, default=str)
    except Exception:
        preview = str(safe)
    scrubbed = scrub_secrets(preview)
    notes: list[str] = []
    if scrubbed != preview or safe != dict(arguments):
        notes.append("part of this was redacted")
    if len(scrubbed) > ARGS_PREVIEW_LIMIT:
        hidden = len(scrubbed) - (ARGS_PREVIEW_LIMIT - 1)
        scrubbed = scrubbed[: ARGS_PREVIEW_LIMIT - 1] + "…"
        notes.append(f"{hidden} more characters are not shown")
    if notes:
        # Approving runs the whole call, so the approver is told outright when
        # the prompt is not showing all of it.
        scrubbed += f"\n[{'; '.join(notes)}: you are approving more than you can read here]"
    return scrubbed


__all__ = [
    "APPROVE_ACTION_ID",
    "ARGS_PREVIEW_LIMIT",
    "DENY_ACTION_ID",
    "MAX_APPROVAL_WAIT_SECONDS",
    "ApprovalBroker",
    "ApprovalPrompter",
    "approval_tool_hooks",
    "arguments_preview",
]
