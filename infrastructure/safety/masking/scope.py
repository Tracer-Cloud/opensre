"""Investigation-scoped output masking for tool results.

:mod:`infrastructure.safety.masking.rules` masks identifiers with stable
placeholders (``<HOSTNAME_0>``…) so external text can be sent to a model and
restored later. Stability only holds within one :class:`MaskingRules` instance,
and an investigation makes many tool calls — possibly concurrently — so the
mapping must be *shared by the whole investigation*, not copied per call. This
module owns that mapping:

- :class:`InvestigationMasking` is one placeholder allocator per investigation
  (a session). Every tool call of that investigation masks through the same
  instance; the lock guards placeholder allocation only, never the tool call.
- A host with a session (the interactive shell, a gateway conversation) puts the
  session's allocator into ``tool_resources`` under
  :data:`MASKING_STATE_RESOURCE_KEY`; the tool executor binds it around each
  tool call with :func:`masking_scope`. ``/new`` and ``/resume`` start a new
  *namespace* (:meth:`InvestigationMasking.new_namespace`) so labels that
  already appear in replayed evidence are never handed to a different value.
- Without a session (one-shot CLI runs) every call shares one process-wide
  allocator.
- Masking that is off is the identity and never parses its configuration;
  masking that is on but misconfigured fails *closed*: every result that would
  be masked raises :class:`MaskingMisconfiguredError` inside the tool call, so
  the tool returns a structured error instead of unmasked text — other tools
  in the batch are unaffected.

Tools ask for the current rules with :func:`current_masking_rules`, whose
``mask_value`` also masks mapping *keys*, since SQL column aliases and
attribute names are text a model wrote or a server rendered.
"""

from __future__ import annotations

import threading
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Protocol

from infrastructure.safety.masking.policy import MaskingPolicy
from infrastructure.safety.masking.rules import MaskingRules

MASKING_STATE_RESOURCE_KEY = "masking_state"
"""``tool_resources`` key holding the session's :class:`InvestigationMasking`."""

NAMESPACE_SIZE = 1000
"""Labels per kind per namespace; a restored transcript starts above the previous namespace."""

_bound: ContextVar[_Rules | None] = ContextVar("masking_rules", default=None)
_PROCESS_DEFAULT: InvestigationMasking | None = None
_PROCESS_DEFAULT_LOCK = threading.Lock()


class MaskingMisconfiguredError(RuntimeError):
    """Masking is enabled but its configuration is invalid; the result was withheld, not sent."""


class _Rules(Protocol):
    """What a tool call masks through: ``mask``, ``mask_value`` (keys included), ``placeholder_map``."""

    def mask(self, text: str) -> str:
        """Mask one string."""

    def mask_value(self, value: Any) -> Any:
        """Mask strings anywhere in a structure, mapping keys included."""

    @property
    def placeholder_map(self) -> dict[str, str]:
        """Placeholders learned so far, placeholder -> original."""


class _SharedRules(_Rules):
    """One :class:`MaskingRules` shared by every call of an investigation.

    Concurrent read tools run on worker threads; the lock serializes placeholder
    allocation only (the regex scan and replacement), never the tool call.
    """

    def __init__(self, rules: MaskingRules) -> None:
        self._rules = rules
        self._lock = threading.Lock()

    @property
    def placeholder_map(self) -> dict[str, str]:
        with self._lock:
            return self._rules.placeholder_map

    def mask(self, text: str) -> str:
        with self._lock:
            return self._rules.mask(text)

    def mask_value(self, value: Any) -> Any:
        with self._lock:
            return _mask_value_with_keys(self._rules, value)


class _MisconfiguredRules(_Rules):
    """Fail closed: withholding every masked result rather than leaking unmasked text."""

    def __init__(self, problem: str) -> None:
        self._problem = problem

    @property
    def placeholder_map(self) -> dict[str, str]:
        return {}

    def mask(self, text: str) -> str:
        del text  # the text is never emitted, masked or not
        raise MaskingMisconfiguredError(self._problem)

    def mask_value(self, value: Any) -> Any:
        del value
        raise MaskingMisconfiguredError(self._problem)


def _mask_value_with_keys(rules: MaskingRules, value: Any) -> Any:
    if isinstance(value, str):
        return rules.mask(value)
    if isinstance(value, dict):
        return {
            (rules.mask(key) if isinstance(key, str) else key): _mask_value_with_keys(rules, item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_mask_value_with_keys(rules, item) for item in value]
    if isinstance(value, tuple):
        return tuple(_mask_value_with_keys(rules, item) for item in value)
    return value


class InvestigationMasking:
    """One placeholder allocator per investigation (a session)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._generation = 0
        self._rules: _Rules | None = None
        self._policy_key: tuple[Any, ...] | None = None
        # Labels learned before the latest namespace change: the same value keeps
        # its label across ``/resume`` of the live session, while new values
        # allocate above the previous namespace.
        self._carried_map: dict[str, str] = {}

    @property
    def generation(self) -> int:
        with self._lock:
            return self._generation

    def new_namespace(self) -> None:
        """Start a fresh label namespace while keeping the values already mapped.

        Called by ``/new`` and ``/resume``: a restored transcript may replay
        ``<HOSTNAME_3>`` from an earlier namespace, so new allocations start
        above it and can never reassign that label to a different value.
        """
        with self._lock:
            self._generation += 1
            if self._rules is not None:
                self._carried_map = dict(self._rules.placeholder_map)
            self._rules = None

    @property
    def placeholder_map(self) -> dict[str, str]:
        with self._lock:
            return dict(self._rules.placeholder_map) if self._rules is not None else {}

    def rules(self) -> _Rules:
        """The investigation's shared rules; misconfiguration is reported here, never raised.

        The rules are rebuilt when the policy changes (the environment is re-read on
        every call — a few ``getenv``s) so a process that flips ``OPENSRE_MASK_ENABLED``
        mid-run does not keep stale rules; the learned mappings carry over.
        """
        with self._lock:
            policy_key = _policy_fingerprint()
            if self._rules is None or policy_key is None or policy_key != self._policy_key:
                self._rules = self._build(policy_key)
            return self._rules

    def _build(self, policy_key: tuple[Any, ...] | None) -> _Rules:
        try:
            policy = MaskingPolicy.from_env()
            rules = MaskingRules(policy, placeholder_map=self._carried_map)
            rules.start_numbering_at(self._generation * NAMESPACE_SIZE)
            self._policy_key = _policy_fingerprint_of(policy)
            return _SharedRules(rules)
        except Exception as exc:  # ValidationError from a malformed policy, or anything else
            self._policy_key = policy_key
            return _MisconfiguredRules(
                f"output masking is misconfigured: {type(exc).__name__}: {exc}"
            )

    def __init_subclass__(cls) -> None:  # pragma: no cover - not meant to be subclassed
        raise TypeError("InvestigationMasking is final")


def _policy_fingerprint_of(policy: MaskingPolicy) -> tuple[Any, ...]:
    return (policy.enabled, tuple(policy.kinds), tuple(sorted(policy.extra_patterns.items())))


def _policy_fingerprint() -> tuple[Any, ...] | None:
    """The current policy's identity, or ``None`` when it cannot even be built."""
    try:
        return _policy_fingerprint_of(MaskingPolicy.from_env())
    except Exception:
        return None


def _process_default() -> InvestigationMasking:
    """One allocator per process for hosts without a session."""
    global _PROCESS_DEFAULT
    with _PROCESS_DEFAULT_LOCK:
        if _PROCESS_DEFAULT is None:
            _PROCESS_DEFAULT = InvestigationMasking()
        return _PROCESS_DEFAULT


def masking_state_for(session: Any) -> InvestigationMasking | None:
    """The session's allocator, or ``None`` when the host has no session concept."""
    state = getattr(session, "masking", None)
    return state if isinstance(state, InvestigationMasking) else None


@contextmanager
def masking_scope(resources: Mapping[str, Any]) -> Iterator[None]:
    """Bind the investigation's shared rules around one tool call.

    Never raises: a misconfigured policy is reported by the bound rules when a
    result is masked, inside the tool's own exception handling.
    """
    state = resources.get(MASKING_STATE_RESOURCE_KEY)
    rules = state.rules() if isinstance(state, InvestigationMasking) else _process_default().rules()
    token = _bound.set(rules)
    try:
        yield
    finally:
        _bound.reset(token)


def current_masking_rules() -> _Rules:
    """The bound investigation's rules, or the process-wide allocator when none is bound."""
    return _bound.get() or _process_default().rules()


def clear_process_default_for_tests() -> None:
    global _PROCESS_DEFAULT
    with _PROCESS_DEFAULT_LOCK:
        _PROCESS_DEFAULT = None


__all__ = [
    "MASKING_STATE_RESOURCE_KEY",
    "NAMESPACE_SIZE",
    "InvestigationMasking",
    "MaskingMisconfiguredError",
    "clear_process_default_for_tests",
    "current_masking_rules",
    "masking_scope",
    "masking_state_for",
]
