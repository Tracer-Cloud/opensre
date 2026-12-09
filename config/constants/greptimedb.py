"""GreptimeDB environment variable names."""

from __future__ import annotations

GREPTIMEDB_URL_ENV = "GREPTIMEDB_URL"
GREPTIMEDB_DATABASE_ENV = "GREPTIMEDB_DATABASE"
GREPTIMEDB_USERNAME_ENV = "GREPTIMEDB_USERNAME"
GREPTIMEDB_PASSWORD_ENV = "GREPTIMEDB_PASSWORD"
GREPTIMEDB_LOGS_TABLE_ENV = "GREPTIMEDB_LOGS_TABLE"
GREPTIMEDB_TRACES_TABLE_ENV = "GREPTIMEDB_TRACES_TABLE"
GREPTIMEDB_TIMEOUT_SECONDS_ENV = "GREPTIMEDB_TIMEOUT_SECONDS"
GREPTIMEDB_MAX_RESULTS_ENV = "GREPTIMEDB_MAX_RESULTS"
GREPTIMEDB_INSTANCES_ENV = "GREPTIMEDB_INSTANCES"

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
DEFAULT_GREPTIMEDB_PROMQL_STEP_SECONDS = 60
#: Evaluations a single range query may ask the backend for per series.
GREPTIMEDB_MAX_PROMQL_POINTS = 20_000
#: Bytes of a PromQL response the client reads before refusing it: the series
#: cap applies after parsing, so this bounds the download itself.
GREPTIMEDB_MAX_PROMQL_RESPONSE_BYTES = 32 * 1024 * 1024

__all__ = [
    "DEFAULT_GREPTIMEDB_LOGS_TABLE",
    "DEFAULT_GREPTIMEDB_MAX_RESULTS",
    "DEFAULT_GREPTIMEDB_PROMQL_STEP_SECONDS",
    "DEFAULT_GREPTIMEDB_TIMEOUT_SECONDS",
    "DEFAULT_GREPTIMEDB_TRACES_TABLE",
    "GREPTIMEDB_MAX_PROMQL_POINTS",
    "GREPTIMEDB_MAX_PROMQL_RESPONSE_BYTES",
    "GREPTIMEDB_MAX_RESULTS_HARD_CAP",
    "GREPTIMEDB_DATABASE_ENV",
    "GREPTIMEDB_INSTANCES_ENV",
    "GREPTIMEDB_LOGS_TABLE_ENV",
    "GREPTIMEDB_MAX_RESULTS_ENV",
    "GREPTIMEDB_PASSWORD_ENV",
    "GREPTIMEDB_TIMEOUT_SECONDS_ENV",
    "GREPTIMEDB_TRACES_TABLE_ENV",
    "GREPTIMEDB_URL_ENV",
    "GREPTIMEDB_USERNAME_ENV",
]
