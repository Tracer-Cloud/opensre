"""Redact the response fields AWS's own service models mark ``sensitive``.

Botocore ships each service's API model, and the model flags members such as
Secrets Manager ``SecretString``, a Chime ``JoinToken`` or an AgentCore
``apiKey`` as sensitive. Redacting by that flag covers every service the
installed botocore knows, including fields whose names no keyword list would
catch. Responses are walked alongside the operation's output shape, so a
field is only redacted where the model says it is sensitive.
"""

from __future__ import annotations

from functools import cache
from typing import Any

import botocore.session
from botocore import xform_name
from botocore.exceptions import UnknownServiceError
from botocore.model import ListShape, MapShape, ServiceModel, Shape, StructureShape


@cache
def _service_model(service: str) -> ServiceModel | None:
    try:
        return botocore.session.get_session().get_service_model(service)
    except UnknownServiceError:
        return None


@cache
def _api_names(service: str) -> dict[str, str]:
    """Client method names (``get_secret_value``) mapped to API names."""
    model = _service_model(service)
    if model is None:
        return {}
    return {xform_name(name): name for name in model.operation_names}


def _redact(shape: Shape, data: Any, redacted: str) -> Any:
    if shape.metadata.get("sensitive"):
        return redacted
    if isinstance(shape, StructureShape) and isinstance(data, dict):
        members = shape.members
        return {
            key: _redact(members[key], value, redacted) if key in members else value
            for key, value in data.items()
        }
    if isinstance(shape, ListShape) and isinstance(data, list):
        return [_redact(shape.member, item, redacted) for item in data]
    if isinstance(shape, MapShape) and isinstance(data, dict):
        return {key: _redact(shape.value, value, redacted) for key, value in data.items()}
    return data


def redact_sensitive_members(service: str, operation: str, data: Any, redacted: str) -> Any:
    """``data`` with every member the operation's output model marks sensitive replaced.

    ``operation`` is the client method name. An unknown service or operation
    leaves ``data`` unchanged; the caller's keyword redaction still applies.
    """
    model = _service_model(service.lower())
    api_name = _api_names(service.lower()).get(operation.lower())
    if model is None or api_name is None:
        return data
    output = model.operation_model(api_name).output_shape
    return data if output is None else _redact(output, data, redacted)


__all__ = ["redact_sensitive_members"]
