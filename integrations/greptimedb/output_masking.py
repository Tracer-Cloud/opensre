"""Apply the repo's output-masking policy to every GreptimeDB tool result.

Log lines, span names, SQL text and column names, and server error text are
external text that reaches model input and the evidence catalog. The policy
(``infrastructure.safety.masking``, opt-in via ``OPENSRE_MASK_ENABLED``)
replaces identifiers such as hostnames, IPs, emails and service names with
placeholders; when it is off this module is the identity.

Two properties matter for an investigation and are implemented here, inside
the integration, so no harness change is needed:

- **One mapping per process.** A fresh ``MaskingRules`` per result would hand
  the *same* placeholder (``<HOSTNAME_0>``) to two different hosts across two
  calls — a false correlation in the evidence. Every result masks through one
  shared ``MaskingRules``; the lock guards placeholder allocation only, never
  the tool call, so concurrency-safe calls still run in parallel.
- **Fail closed.** Masking that is disabled never parses its configuration, so
  a malformed ``OPENSRE_MASK_EXTRA_REGEX`` cannot break unrelated tools. Masking
  that is enabled but misconfigured withholds every masked result with a
  structured error instead of leaking unmasked text.

Mapping *keys* are masked too (SQL aliases and attribute names are text a model
wrote or a server rendered), and every tool return — successful payloads and
``tool_unavailable`` envelopes alike — passes through :func:`mask_tool_output`.
"""

from __future__ import annotations

import os
import threading
from typing import Any, Protocol

from core.tool_framework.utils import tool_unavailable
from infrastructure.safety.masking import MaskingPolicy, MaskingRules

# The masking environment names are owned by the masking package, never re-declared here.
_MASKING_ENABLED_ENV = MaskingPolicy._ENV_ENABLED
_MASKING_KINDS_ENV = MaskingPolicy._ENV_KINDS
_MASKING_EXTRA_REGEX_ENV = MaskingPolicy._ENV_EXTRA_REGEX


class MaskingMisconfiguredError(RuntimeError):
    """Masking is enabled but its configuration is invalid; the result was withheld, not sent."""


class _Rules(Protocol):
    """What a tool call masks through: ``mask``, ``mask_value`` (keys included), ``placeholder_map``."""

    def mask(self, text: str) -> str:
        """Mask one string."""

    def mask_value(self, value: Any) -> Any:
        """Mask strings anywhere in a structure, mapping keys included."""

    def unmask_value(self, value: Any) -> Any:
        """Restore known placeholders anywhere in a structure (model-supplied arguments)."""

    @property
    def placeholder_map(self) -> dict[str, str]:
        """Placeholders learned so far, placeholder -> original."""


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


class _IdentityRules:
    """Masking is off: pass everything through, configuration untouched."""

    def mask(self, text: str) -> str:
        return text

    def mask_value(self, value: Any) -> Any:
        return value

    def unmask_value(self, value: Any) -> Any:
        return value

    @property
    def placeholder_map(self) -> dict[str, str]:
        return {}


class _SharedRules:
    """One ``MaskingRules`` shared by every call; the lock serializes allocation only."""

    def __init__(self, rules: MaskingRules) -> None:
        self._rules = rules
        self._lock = threading.Lock()

    def mask(self, text: str) -> str:
        with self._lock:
            return self._rules.mask(text)

    def mask_value(self, value: Any) -> Any:
        with self._lock:
            return _mask_value_with_keys(self._rules, value)

    def unmask_value(self, value: Any) -> Any:
        # Restoring only reads the learned map, so it needs no lock.
        return self._rules.unmask_value(value)

    @property
    def placeholder_map(self) -> dict[str, str]:
        with self._lock:
            return self._rules.placeholder_map


class _MisconfiguredRules:
    """Fail closed: withholding every masked result rather than leaking unmasked text."""

    def __init__(self, problem: str) -> None:
        self._problem = problem

    def mask(self, text: str) -> str:
        del text  # the text is never emitted, masked or not
        raise MaskingMisconfiguredError(self._problem)

    def mask_value(self, value: Any) -> Any:
        del value
        raise MaskingMisconfiguredError(self._problem)

    def unmask_value(self, value: Any) -> Any:
        # Input restoration never withholds; only the output side fails closed.
        return value

    @property
    def placeholder_map(self) -> dict[str, str]:
        return {}


_LOCK = threading.Lock()
_RULES: _Rules | None = None
_FINGERPRINT: tuple[str, ...] | None = None


def _masking_enabled() -> bool:
    return os.getenv(_MASKING_ENABLED_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


def _environment_fingerprint() -> tuple[str, ...]:
    """The raw masking variables — compared, never parsed, so a malformed value cannot raise here."""
    return tuple(
        os.getenv(name, "")
        for name in (_MASKING_ENABLED_ENV, _MASKING_KINDS_ENV, _MASKING_EXTRA_REGEX_ENV)
    )


def _build() -> _Rules:
    if not _masking_enabled():
        # Identity without touching the policy: a malformed kinds list or regex
        # in the environment must not be able to break tools when masking is off.
        return _IdentityRules()
    try:
        return _SharedRules(MaskingRules(MaskingPolicy.from_env()))
    except Exception as exc:  # ValidationError from a malformed policy
        return _MisconfiguredRules(f"output masking is misconfigured: {type(exc).__name__}: {exc}")


def current_masking_rules() -> _Rules:
    """The process-wide rules, rebuilt when the masking environment changes.

    Rebuilt on change rather than built once, so a process (or test session)
    that flips ``OPENSRE_MASK_ENABLED`` does not keep stale rules. The learned
    mappings are kept: the same host keeps its label.
    """
    global _RULES, _FINGERPRINT
    fingerprint = _environment_fingerprint()
    with _LOCK:
        if _RULES is None or fingerprint != _FINGERPRINT:
            _RULES = _build()
            _FINGERPRINT = fingerprint
        return _RULES


def reset_masking_for_tests() -> None:
    """Forget the process-wide rules so the next call re-reads the environment."""
    global _RULES, _FINGERPRINT
    with _LOCK:
        _RULES = None
        _FINGERPRINT = None


def mask_tool_output[V](value: V) -> V:
    """Mask strings anywhere inside a tool result, including dict keys; other leaves unchanged.

    Typed as identity so a tool can wrap its final ``return`` without further casts.
    """
    import typing

    return typing.cast(V, current_masking_rules().mask_value(value))


def unmask_tool_input[V](value: V) -> V:
    """Restore known placeholders in a model-supplied argument.

    Masked output names a schema ``<HOSTNAME_0>``; the model's next call echoes
    that placeholder back. Restoring it here — with the same mapping that masked
    the output — lets the follow-up query target the real name. Text that is not
    a known placeholder passes through untouched.
    """
    import typing

    return typing.cast(V, current_masking_rules().unmask_value(value))


def masked_tool_unavailable(source: str, error: str, **extra: Any) -> dict[str, Any]:
    """The standard unavailable envelope, masked — failure text is model input too."""
    return mask_tool_output(tool_unavailable(source, error, **extra))


__all__ = [
    "MaskingMisconfiguredError",
    "current_masking_rules",
    "mask_tool_output",
    "masked_tool_unavailable",
    "reset_masking_for_tests",
    "unmask_tool_input",
]
