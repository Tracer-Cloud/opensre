"""Apply the repo's output-masking policy to every GreptimeDB tool result.

Log lines, span names, SQL text and column names, and server error text are
external text that reaches model input and the evidence catalog. The rules come
from :mod:`infrastructure.safety.masking.scope`: the *investigation's* mapping
when the host bound one (so the same host keeps ``<HOSTNAME_0>`` across every
call in the investigation), else the process-wide mapping. Masking is applied
at the final boundary of every tool — successful payloads and failure envelopes
alike — and to mapping keys, not just values. When the policy is off
(``OPENSRE_MASK_ENABLED`` unset) this is the identity.
"""

from __future__ import annotations

from typing import Any, cast

from core.tool_framework.utils import tool_unavailable
from infrastructure.safety.masking.scope import current_masking_rules


def mask_tool_output[V](value: V) -> V:
    """Mask strings anywhere inside a tool result, including dict keys; other leaves unchanged.

    Typed as identity so a tool can wrap its final ``return`` without further casts.
    """
    return cast(V, current_masking_rules().mask_value(value))


def masked_tool_unavailable(source: str, error: str, **extra: Any) -> dict[str, Any]:
    """The standard unavailable envelope, masked — failure text is model input too."""
    return mask_tool_output(tool_unavailable(source, error, **extra))


__all__ = ["mask_tool_output", "masked_tool_unavailable"]
