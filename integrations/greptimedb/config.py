"""GreptimeDB connection settings shared by the catalog, verifier, client, and tools.

GreptimeDB is reached over its HTTP API: SQL through ``POST /v1/sql`` and
Prometheus-compatible queries through ``/v1/promql*``. A connection is always
the installation's host (HTTP endpoint), database, and a username/password pair
sent as HTTP Basic auth — there is no other auth method, so a configuration is
complete only when all four are present.
"""

from __future__ import annotations

import logging
import os
from typing import Any

from pydantic import Field, field_validator

from config.constants.greptimedb import (
    GREPTIMEDB_DATABASE_ENV,
    GREPTIMEDB_LOGS_TABLE_ENV,
    GREPTIMEDB_MAX_RESULTS_ENV,
    GREPTIMEDB_PASSWORD_ENV,
    GREPTIMEDB_TIMEOUT_SECONDS_ENV,
    GREPTIMEDB_TRACES_TABLE_ENV,
    GREPTIMEDB_URL_ENV,
    GREPTIMEDB_USERNAME_ENV,
)
from config.llm_credentials import resolve_env_credential
from config.strict_config import StrictConfigModel
from infrastructure.text.coercion import safe_int
from integrations._validation_helpers import report_classify_failure
from integrations._validators import (
    normalize_str,
    normalize_url,
    normalize_with_default,
)

logger = logging.getLogger(__name__)

DEFAULT_GREPTIMEDB_TIMEOUT_SECONDS = 10.0
DEFAULT_GREPTIMEDB_MAX_RESULTS = 100
#: Hard ceiling on any row cap, so a model-supplied ``limit`` can never ask the
#: server for an unbounded page.
GREPTIMEDB_MAX_RESULTS_HARD_CAP = 200
#: Where GreptimeDB's OTLP ingestion writes log records (verified on v1.3.2:
#: ``timestamp``, ``severity_text``, ``body``, ``trace_id``, JSON attributes).
#: Configurable for custom pipelines, which may name their table differently.
DEFAULT_GREPTIMEDB_LOGS_TABLE = "opentelemetry_logs"
#: Where GreptimeDB's OTLP ingestion writes spans (``trace_id``, ``span_id``,
#: ``parent_span_id`` null for roots, ``service_name``, ``span_name``,
#: ``duration_nano``, ``span_status_code``).
DEFAULT_GREPTIMEDB_TRACES_TABLE = "opentelemetry_traces"


class GreptimeDBConfig(StrictConfigModel):
    """Normalized GreptimeDB HTTP API connection settings."""

    endpoint: str = ""
    database: str = ""
    username: str = ""
    password: str = ""
    logs_table: str = DEFAULT_GREPTIMEDB_LOGS_TABLE
    traces_table: str = DEFAULT_GREPTIMEDB_TRACES_TABLE
    timeout_seconds: float = Field(default=DEFAULT_GREPTIMEDB_TIMEOUT_SECONDS, gt=0)
    max_results: int = Field(
        default=DEFAULT_GREPTIMEDB_MAX_RESULTS, gt=0, le=GREPTIMEDB_MAX_RESULTS_HARD_CAP
    )
    integration_id: str = ""

    _normalize_endpoint = field_validator("endpoint", mode="before")(normalize_url(""))
    _normalize_text = field_validator("database", "username", "password", mode="before")(
        normalize_str()
    )
    _normalize_logs_table = field_validator("logs_table", mode="before")(
        normalize_with_default(DEFAULT_GREPTIMEDB_LOGS_TABLE)
    )
    _normalize_traces_table = field_validator("traces_table", mode="before")(
        normalize_with_default(DEFAULT_GREPTIMEDB_TRACES_TABLE)
    )

    @property
    def has_partial_basic_credentials(self) -> bool:
        """A username without a password, or the reverse: unusable, never sent."""
        return bool(self.username) != bool(self.password)

    @property
    def is_configured(self) -> bool:
        """Host, database, username and password all present and the credential pair coherent."""
        return bool(self.endpoint and self.database and self.username and self.password)

    def auth_conflict(self) -> str | None:
        """Why the stored credentials cannot be used as-is, or ``None`` when they can.

        The rule lives here rather than in setup so ``integrations verify`` and
        runtime classification disagree on nothing: half-filled basic auth can
        never authenticate.
        """
        if self.has_partial_basic_credentials:
            return "Provide both username and password for basic auth, or leave both blank."
        return None


def build_greptimedb_config(raw: dict[str, Any] | None) -> GreptimeDBConfig:
    """Build a normalized config from store/env credentials."""
    return GreptimeDBConfig.model_validate(raw or {})


def greptimedb_config_from_env() -> GreptimeDBConfig | None:
    """Load a config from env vars, or ``None`` when no host is configured.

    The password is resolved from the keyring only once the plain ``GREPTIMEDB_URL``
    and ``GREPTIMEDB_USERNAME`` say a connection is being configured, so an
    unconfigured install never pays the credentials-file roundtrip.
    """
    endpoint = os.getenv(GREPTIMEDB_URL_ENV, "").strip()
    if not endpoint:
        return None
    username = os.getenv(GREPTIMEDB_USERNAME_ENV, "").strip()
    return build_greptimedb_config(
        {
            "endpoint": endpoint,
            "database": os.getenv(GREPTIMEDB_DATABASE_ENV, ""),
            "username": username,
            "logs_table": os.getenv(GREPTIMEDB_LOGS_TABLE_ENV, ""),
            "traces_table": os.getenv(GREPTIMEDB_TRACES_TABLE_ENV, ""),
            "timeout_seconds": safe_float(
                os.getenv(GREPTIMEDB_TIMEOUT_SECONDS_ENV, ""), DEFAULT_GREPTIMEDB_TIMEOUT_SECONDS
            ),
            "max_results": safe_int(
                os.getenv(GREPTIMEDB_MAX_RESULTS_ENV, ""), DEFAULT_GREPTIMEDB_MAX_RESULTS
            ),
            # The keyring roundtrip only happens once the cheap fields say a
            # connection is being configured.
            "password": resolve_env_credential(GREPTIMEDB_PASSWORD_ENV) if username else "",
        }
    )


def safe_float(value: Any, default: float) -> float:
    """Return *value* coerced to ``float``, or *default* on bad or non-positive input."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if number > 0 else default


def greptimedb_is_available(sources: dict[str, dict]) -> bool:
    """Whether a classified GreptimeDB config is resolved for this turn.

    Contract: tools are offered as soon as host, database, username and password
    classify — from the store or the environment — without a network call per
    turn. Reachability is proven explicitly by ``opensre integrations verify
    greptimedb`` and implicitly by the first request, which reports a connection
    failure as a structured error naming that command.
    """
    gd = sources.get("greptimedb", {})
    return bool(gd.get("connection_verified") and gd.get("endpoint"))


def greptimedb_extract_params(sources: dict[str, dict]) -> dict[str, Any]:
    """Connection params for a tool call, taken from the resolved integration only."""
    gd = sources.get("greptimedb", {})
    return {
        "endpoint": str(gd.get("endpoint", "")).strip(),
        "database": str(gd.get("database", "")).strip(),
        "username": str(gd.get("username", "")).strip(),
        "password": str(gd.get("password", "")).strip(),
        "logs_table": str(gd.get("logs_table", "") or DEFAULT_GREPTIMEDB_LOGS_TABLE).strip(),
        "traces_table": str(gd.get("traces_table", "") or DEFAULT_GREPTIMEDB_TRACES_TABLE).strip(),
        "timeout_seconds": gd.get("timeout_seconds", DEFAULT_GREPTIMEDB_TIMEOUT_SECONDS),
        "max_results": gd.get("max_results", DEFAULT_GREPTIMEDB_MAX_RESULTS),
        "integration_id": str(gd.get("integration_id", "")).strip(),
    }


#: Settings the setup wizard never asks for; the environment is their source.
_OPTIONAL_ENV_SETTINGS: tuple[tuple[str, str], ...] = (
    ("logs_table", GREPTIMEDB_LOGS_TABLE_ENV),
    ("traces_table", GREPTIMEDB_TRACES_TABLE_ENV),
    ("timeout_seconds", GREPTIMEDB_TIMEOUT_SECONDS_ENV),
    ("max_results", GREPTIMEDB_MAX_RESULTS_ENV),
)


def optional_settings_from_env() -> dict[str, str]:
    """Optional settings currently set in the environment; blank variables are omitted."""
    present: dict[str, str] = {}
    for field, env in _OPTIONAL_ENV_SETTINGS:
        value = os.getenv(env, "").strip()
        if value:
            present[field] = value
    return present


def resolve_config(credentials: dict[str, Any] | None, *, record_id: str = "") -> GreptimeDBConfig:
    """The one option resolution shared by runtime classification and setup verification.

    Optional settings the credentials do not carry come from the environment, so
    the setup probe honours ``GREPTIMEDB_TIMEOUT_SECONDS`` or a smaller
    ``GREPTIMEDB_MAX_RESULTS`` exactly like a later tool call would; every field
    the credentials do carry wins.
    """
    known = GreptimeDBConfig.model_fields
    raw = {
        **optional_settings_from_env(),
        **{key: value for key, value in (credentials or {}).items() if key in known},
        "integration_id": record_id,
    }
    return build_greptimedb_config(raw)


def classify(
    credentials: dict[str, Any], record_id: str
) -> tuple[GreptimeDBConfig | None, str | None]:
    """Classify credentials as a GreptimeDB integration.

    Only recognized when host, database, username and password are all present
    (``GreptimeDBConfig.is_configured``). Optional settings (table names, timeout,
    row cap) that the record does not carry come from the
    environment, so a store record written by the four-field setup wizard never
    silently overrides ``GREPTIMEDB_LOGS_TABLE``, ``GREPTIMEDB_TIMEOUT_SECONDS`` and
    friends; the record still wins for every field it holds.
    """
    known = GreptimeDBConfig.model_fields
    raw = {
        **optional_settings_from_env(),
        **{key: value for key, value in credentials.items() if key in known},
    }
    try:
        cfg = build_greptimedb_config({**raw, "integration_id": record_id})
    except Exception as exc:
        report_classify_failure(exc, logger=logger, integration="greptimedb", record_id=record_id)
        return None, None
    if cfg.is_configured:
        return cfg, "greptimedb"
    return None, None


def clamp_limit(limit: int, max_results: int) -> int:
    """Clamp a requested row cap to ``[1, min(max_results, HARD_CAP)]``."""
    ceiling = max(1, min(int(max_results), GREPTIMEDB_MAX_RESULTS_HARD_CAP))
    return max(1, min(int(limit), ceiling))


__all__ = [
    "DEFAULT_GREPTIMEDB_LOGS_TABLE",
    "DEFAULT_GREPTIMEDB_MAX_RESULTS",
    "DEFAULT_GREPTIMEDB_TIMEOUT_SECONDS",
    "DEFAULT_GREPTIMEDB_TRACES_TABLE",
    "GREPTIMEDB_MAX_RESULTS_HARD_CAP",
    "GreptimeDBConfig",
    "build_greptimedb_config",
    "clamp_limit",
    "classify",
    "greptimedb_config_from_env",
    "greptimedb_extract_params",
    "greptimedb_is_available",
    "optional_settings_from_env",
    "resolve_config",
    "safe_float",
]
