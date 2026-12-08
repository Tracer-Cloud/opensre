"""Named-instance selection for the GreptimeDB tools.

``GREPTIMEDB_INSTANCES`` may configure several connections (``prod``, ``staging``…).
The catalog publishes them under ``_all_greptimedb_instances``; the tools expose
an optional model-facing ``instance`` argument and resolve it here. An unknown
name is refused — never silently answered from the default instance, which
would investigate the wrong database.
"""

from __future__ import annotations

from typing import Any

from integrations.greptimedb.config import (
    DEFAULT_GREPTIMEDB_MAX_RESULTS,
    DEFAULT_GREPTIMEDB_TIMEOUT_SECONDS,
)

CONNECTION_KEYS: tuple[str, ...] = (
    "endpoint",
    "database",
    "username",
    "password",
    "timeout_seconds",
    "max_results",
)
DEFAULT_INSTANCE = "default"


def connection(
    *,
    endpoint: str,
    database: str,
    username: str,
    password: str,
    timeout_seconds: float = DEFAULT_GREPTIMEDB_TIMEOUT_SECONDS,
    max_results: int = DEFAULT_GREPTIMEDB_MAX_RESULTS,
) -> dict[str, Any]:
    """The default connection's parameters, in the shape :func:`resolve_connection` returns."""
    return {
        "endpoint": endpoint,
        "database": database,
        "username": username,
        "password": password,
        "timeout_seconds": timeout_seconds,
        "max_results": max_results,
    }


def instances_from_sources(sources: dict[str, dict]) -> dict[str, dict[str, Any]]:
    """``name -> connection params`` for every configured instance; the default instance comes first."""
    from integrations.selectors import _as_dict, get_instances

    out: dict[str, dict[str, Any]] = {}
    for entry in get_instances(sources, "greptimedb"):
        name = str(entry.get("name") or DEFAULT_INSTANCE).strip().lower() or DEFAULT_INSTANCE
        # Classified instances carry a pydantic config object, env-only ones a dict.
        params = _as_dict(entry.get("config")) or {}
        # Optional settings the instance record omits fall back to the defaults,
        # so a named instance is as usable as the default one.
        out[name] = {
            "endpoint": str(params.get("endpoint") or ""),
            "database": str(params.get("database") or ""),
            "username": str(params.get("username") or ""),
            "password": str(params.get("password") or ""),
            "timeout_seconds": params.get("timeout_seconds") or DEFAULT_GREPTIMEDB_TIMEOUT_SECONDS,
            "max_results": params.get("max_results") or DEFAULT_GREPTIMEDB_MAX_RESULTS,
        }
    return out


def resolve_connection(
    instance: str | None,
    instances: dict[str, dict[str, Any]],
    default: dict[str, Any],
) -> tuple[dict[str, Any], str, str | None]:
    """``(connection, instance_name, problem)`` for a tool call.

    No requested name means the default (first) instance. A requested name that
    is not configured is a problem naming the configured instances; the caller
    reports it instead of falling back.
    """
    requested = (instance or "").strip().lower()
    if not requested:
        return default, next(iter(instances), DEFAULT_INSTANCE), None
    if requested not in instances:
        names = ", ".join(sorted(instances)) or "none"
        return {}, requested, f"Unknown GreptimeDB instance {instance!r}; configured: {names}."
    return instances[requested], requested, None


__all__ = [
    "CONNECTION_KEYS",
    "DEFAULT_INSTANCE",
    "connection",
    "instances_from_sources",
    "resolve_connection",
]
