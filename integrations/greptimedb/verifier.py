"""GreptimeDB integration verifier — credential coherence, then a live ``SELECT 1``.

Basic auth is all-or-nothing; that rule is enforced here rather than in a
setup-only hook, so ``opensre integrations setup`` and ``opensre integrations
verify`` agree on what "configured" means for every surface, including a
hand-edited store.
"""

from __future__ import annotations

from typing import Any

from integrations.greptimedb.client import GreptimeDBClient
from integrations.greptimedb.config import resolve_config
from integrations.verification import register_verifier, result

MISSING_DETAIL = (
    "GreptimeDB configuration is incomplete. Provide the installation's host "
    "(GREPTIMEDB_URL), database (GREPTIMEDB_DATABASE), username (GREPTIMEDB_USERNAME) "
    "and password (GREPTIMEDB_PASSWORD)."
)


@register_verifier("greptimedb")
def verify_greptimedb(source: str, config: dict[str, Any]) -> dict[str, str]:
    """Report why a config cannot be used, or probe the server with it."""
    try:
        normalized = resolve_config(config)
    except Exception as err:
        return result("greptimedb", source, "missing", str(err))
    conflict = normalized.auth_conflict()
    if conflict:
        return result("greptimedb", source, "failed", conflict)
    if not normalized.is_configured:
        return result("greptimedb", source, "missing", MISSING_DETAIL)
    with GreptimeDBClient(normalized) as client:
        probe = client.probe_access()
    return result("greptimedb", source, probe.status, probe.detail)


__all__ = ["MISSING_DETAIL", "verify_greptimedb"]
