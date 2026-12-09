"""Environment gate for the GreptimeDB e2e suite (see tests/e2e/AGENTS.md).

Two ways to satisfy it, checked in order:

1. ``GREPTIMEDB_LOCAL_STACK=1`` — the Docker stack from
   ``make greptimedb-local-up && make greptimedb-local-seed``. Connection
   details are the stack's defaults; the seeded ids are then asserted exactly.
2. Real credentials: ``GREPTIMEDB_URL``, ``GREPTIMEDB_DATABASE``,
   ``GREPTIMEDB_USERNAME``, ``GREPTIMEDB_PASSWORD`` (the integration's own
   variables, read from the project ``.env`` or the process environment).

Without either the suite skips, naming what is missing. A server that cannot be
reached is a skip too (CI flake), never an error.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

import httpx
import pytest

from config.constants.greptimedb import (
    GREPTIMEDB_DATABASE_ENV,
    GREPTIMEDB_PASSWORD_ENV,
    GREPTIMEDB_URL_ENV,
    GREPTIMEDB_USERNAME_ENV,
)
from config.constants.paths import PROJECT_ROOT
from config.grafana_cloud import load_env
from integrations.greptimedb.local_stack.seed import (
    DEFAULT_PORT_ENV,
    PLACEHOLDER_PASSWORD,
    PLACEHOLDER_USERNAME,
)

LOCAL_STACK_ENV = "GREPTIMEDB_LOCAL_STACK"
DEFAULT_LOCAL_PORT = "4000"
_CREDENTIAL_ENVS = (
    GREPTIMEDB_URL_ENV,
    GREPTIMEDB_DATABASE_ENV,
    GREPTIMEDB_USERNAME_ENV,
    GREPTIMEDB_PASSWORD_ENV,
)


@dataclass(frozen=True)
class GreptimeDBTarget:
    """How to reach the server under test, and whether it is the seeded local stack."""

    url: str
    database: str
    username: str
    password: str
    seeded: bool


def _local_stack_target() -> GreptimeDBTarget:
    port = os.getenv(DEFAULT_PORT_ENV, DEFAULT_LOCAL_PORT) or DEFAULT_LOCAL_PORT
    return GreptimeDBTarget(
        url=f"http://127.0.0.1:{port}",
        database="public",
        username=PLACEHOLDER_USERNAME,
        password=PLACEHOLDER_PASSWORD,
        seeded=True,
    )


def _configured_target() -> GreptimeDBTarget:
    return GreptimeDBTarget(
        url=os.getenv(GREPTIMEDB_URL_ENV, "").strip(),
        database=os.getenv(GREPTIMEDB_DATABASE_ENV, "").strip(),
        username=os.getenv(GREPTIMEDB_USERNAME_ENV, "").strip(),
        password=os.getenv(GREPTIMEDB_PASSWORD_ENV, "").strip(),
        seeded=False,
    )


def require_greptimedb_env() -> GreptimeDBTarget:
    """Return the target and export its credentials for catalog classification, or skip."""
    load_env(PROJECT_ROOT / ".env")
    if os.getenv(LOCAL_STACK_ENV, "").strip().lower() in {"1", "true", "yes"}:
        target = _local_stack_target()
    else:
        target = _configured_target()
        missing = [
            name
            for name, value in zip(
                _CREDENTIAL_ENVS, (target.url, target.database, target.username, target.password)
            )
            if not value
        ]
        if missing:
            pytest.skip(
                "GreptimeDB e2e needs credentials; missing env vars: "
                + ", ".join(missing)
                + f" (or set {LOCAL_STACK_ENV}=1 after `make greptimedb-local-up greptimedb-local-seed`)"
            )
    for name, value in zip(
        _CREDENTIAL_ENVS, (target.url, target.database, target.username, target.password)
    ):
        os.environ[name] = value
    os.environ.pop("GREPTIMEDB_INSTANCES", None)
    try:
        status = httpx.get(f"{target.url}/v1/health", timeout=5).status_code
    except httpx.HTTPError as exc:
        pytest.skip(
            f"GreptimeDB at {target.url} is unreachable ({type(exc).__name__}); CI flake or stack not up"
        )
    if status != 200:
        pytest.skip(f"GreptimeDB at {target.url} answered /v1/health with HTTP {status}")
    return target


__all__ = ["GreptimeDBTarget", "LOCAL_STACK_ENV", "require_greptimedb_env"]
