"""Backend-aware availability check for GreptimeDB tools.

The synthetic harnesses under ``tests/synthetic/`` inject a fixture ``_backend``
object via the integration source dict so tools can run against mocks. This
helper accepts either real connection-verified credentials or a fixture backend,
so vendor tools share one consistent availability check. It never gates on
incident-specific fields (a service or trace id) — those are model arguments.
"""

from __future__ import annotations

from integrations.greptimedb.config import greptimedb_is_available


def greptimedb_available_or_backend(sources: dict[str, dict]) -> bool:
    """Available when a verified config is resolved OR a fixture backend is injected."""
    if sources.get("greptimedb", {}).get("_backend"):
        return True
    return greptimedb_is_available(sources)


__all__ = ["greptimedb_available_or_backend"]
