"""Named-instance selection for the GreptimeDB tools.

``GREPTIMEDB_INSTANCES`` may configure several connections (``prod``, ``staging``…).
The catalog publishes them under ``_all_greptimedb_instances``; the tools expose
an optional model-facing ``instance`` argument and resolve it here. Two rules
keep an investigation from silently reading the wrong dataset:

- An unknown name is refused — never answered from the default instance.
- The *whole* instance configuration is resolved before anything else is chosen,
  so the selected instance's table names and row ceiling apply, not the first
  instance's; duplicate names (after normalization) are refused outright.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from integrations.greptimedb.config import (
    DEFAULT_GREPTIMEDB_LOGS_TABLE,
    DEFAULT_GREPTIMEDB_MAX_RESULTS,
    DEFAULT_GREPTIMEDB_TIMEOUT_SECONDS,
    DEFAULT_GREPTIMEDB_TRACES_TABLE,
)

CONNECTION_KEYS: tuple[str, ...] = (
    "endpoint",
    "database",
    "username",
    "password",
    "timeout_seconds",
    "max_results",
)
INSTANCE_SETTING_KEYS: tuple[str, ...] = (*CONNECTION_KEYS, "logs_table", "traces_table")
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


@dataclass(frozen=True)
class InstanceIndex:
    """Every configured instance by normalized name, plus a configuration problem if any."""

    instances: dict[str, dict[str, Any]]
    problem: str | None = None


def _normalize_name(raw: Any) -> str:
    return str(raw or DEFAULT_INSTANCE).strip().lower() or DEFAULT_INSTANCE


def instances_from_sources(sources: dict[str, dict]) -> InstanceIndex:
    """Index every configured instance; the default instance comes first.

    Duplicate names after normalization (``prod`` and ``PROD``, or two unnamed
    entries that both become ``default``) would route two different databases
    under one label, so the index carries a problem that refuses every call.
    """
    from integrations.selectors import _as_dict, get_instances

    out: dict[str, dict[str, Any]] = {}
    duplicates: list[str] = []
    for position, entry in enumerate(get_instances(sources, "greptimedb")):
        name = _normalize_name(entry.get("name"))
        # Classified instances carry a pydantic config object, env-only ones a dict.
        params = _as_dict(entry.get("config")) or {}
        if name in out:
            label = name if str(entry.get("name") or "").strip() else "(unnamed)"
            duplicates.append(f"{label!r} at position {position}")
            continue
        # Optional settings an instance omits fall back to the defaults, so a named
        # instance is as usable as the default one.
        out[name] = {
            "endpoint": str(params.get("endpoint") or ""),
            "database": str(params.get("database") or ""),
            "username": str(params.get("username") or ""),
            "password": str(params.get("password") or ""),
            "timeout_seconds": params.get("timeout_seconds") or DEFAULT_GREPTIMEDB_TIMEOUT_SECONDS,
            "max_results": params.get("max_results") or DEFAULT_GREPTIMEDB_MAX_RESULTS,
            "logs_table": str(params.get("logs_table") or DEFAULT_GREPTIMEDB_LOGS_TABLE),
            "traces_table": str(params.get("traces_table") or DEFAULT_GREPTIMEDB_TRACES_TABLE),
        }
    problem = None
    if duplicates:
        problem = (
            "GREPTIMEDB_INSTANCES has duplicate instance names after normalization: "
            + ", ".join(duplicates)
            + ". Each instance needs a unique name; fix the configuration."
        )
    return InstanceIndex(instances=out, problem=problem)


def resolve_connection(
    instance: str | None,
    index: InstanceIndex | None,
    default: dict[str, Any],
) -> tuple[dict[str, Any], str, str | None]:
    """``(connection, instance_name, problem)`` for a tool call.

    No requested name means the default (first) instance; its table settings are
    merged under the connection's scalar parameters. A requested name that is not
    configured is a problem naming the configured instances; a configuration
    problem (duplicate names) refuses every call. The caller reports problems
    instead of falling back.
    """
    instances = index.instances if index is not None else {}
    if index is not None and index.problem is not None:
        return {}, _normalize_name(instance), index.problem
    requested = (instance or "").strip().lower()
    if not requested:
        first = next(iter(instances), DEFAULT_INSTANCE)
        first_settings = {
            k: v for k, v in instances.get(first, {}).items() if k not in CONNECTION_KEYS
        }
        return {**first_settings, **default}, first, None
    if requested not in instances:
        names = ", ".join(sorted(instances)) or "none"
        return {}, requested, f"Unknown GreptimeDB instance {instance!r}; configured: {names}."
    return instances[requested], requested, None


__all__ = [
    "CONNECTION_KEYS",
    "DEFAULT_INSTANCE",
    "INSTANCE_SETTING_KEYS",
    "InstanceIndex",
    "connection",
    "instances_from_sources",
    "resolve_connection",
]
