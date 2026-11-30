"""What GreptimeDB needs before it is considered configured.

Always the same four answers — the installation's host, database, username and
password — sent as HTTP Basic auth. There is no auth picker and no token. A
half-filled credential pair that bypasses the prompts is rejected by
:func:`integrations.greptimedb.verifier.verify_greptimedb`. Table names and
timeout/row-cap settings are env-only (``GREPTIMEDB_LOGS_TABLE``,
``GREPTIMEDB_TRACES_TABLE``, ``GREPTIMEDB_TIMEOUT_SECONDS``, ``GREPTIMEDB_MAX_RESULTS``).
"""

from __future__ import annotations

from config.constants.greptimedb import (
    GREPTIMEDB_DATABASE_ENV,
    GREPTIMEDB_PASSWORD_ENV,
    GREPTIMEDB_URL_ENV,
    GREPTIMEDB_USERNAME_ENV,
)
from integrations.greptimedb.verifier import verify_greptimedb
from integrations.setup_flow import IntegrationSetupSpec, SetupField

ENDPOINT_FIELD = "endpoint"
DATABASE_FIELD = "database"
USERNAME_FIELD = "username"
PASSWORD_FIELD = "password"


def _validate_endpoint(value: str) -> str | None:
    if value.strip().startswith(("http://", "https://")):
        return None
    return "Enter the host's HTTP endpoint, e.g. http://greptimedb.internal:4000."


GREPTIMEDB_SETUP = IntegrationSetupSpec(
    service="greptimedb",
    fields=(
        SetupField(
            name=ENDPOINT_FIELD,
            label="GreptimeDB host",
            prompt="GreptimeDB host (HTTP endpoint, e.g. http://greptimedb.internal:4000)",
            env_var=GREPTIMEDB_URL_ENV,
            validate=_validate_endpoint,
        ),
        SetupField(
            name=DATABASE_FIELD,
            label="Database",
            prompt="Database name",
            env_var=GREPTIMEDB_DATABASE_ENV,
        ),
        SetupField(
            name=USERNAME_FIELD,
            label="Username",
            prompt="Username",
            env_var=GREPTIMEDB_USERNAME_ENV,
        ),
        SetupField(
            name=PASSWORD_FIELD,
            label="Password",
            prompt="Password",
            env_var=GREPTIMEDB_PASSWORD_ENV,
            secret=True,
        ),
    ),
    verify=verify_greptimedb,
)

__all__ = [
    "DATABASE_FIELD",
    "ENDPOINT_FIELD",
    "GREPTIMEDB_SETUP",
    "PASSWORD_FIELD",
    "USERNAME_FIELD",
]
