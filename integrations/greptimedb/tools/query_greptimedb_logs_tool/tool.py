"""GreptimeDB log search tool.

Reads a log table through the columns ``DESCRIBE`` reveals (see
:mod:`integrations.greptimedb.sql_builder`), so the same tool works for the
default ``logs`` table, an OTLP-ingested table, or a custom pipeline's table.
Every filter is structured — service, severity, keywords, trace id — and quoted
into the statement; raw SQL belongs to ``query_greptimedb_sql``.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, cast

from core.domain.types.evidence import record_evidence_entry
from core.tool import SideEffectLevel
from core.tool_framework import tool
from infrastructure.evidence.evidence_compaction import compact_logs, summarize_counts
from infrastructure.text.truncation import truncate
from integrations.greptimedb.availability import greptimedb_available_or_backend
from integrations.greptimedb.client import GreptimeDBClient
from integrations.greptimedb.config import (
    DEFAULT_GREPTIMEDB_LOGS_TABLE,
    DEFAULT_GREPTIMEDB_MAX_RESULTS,
    DEFAULT_GREPTIMEDB_TIMEOUT_SECONDS,
    GreptimeDBConfig,
    clamp_limit,
    greptimedb_extract_params,
)
from integrations.greptimedb.instances import connection as default_connection
from integrations.greptimedb.instances import instances_from_sources, resolve_connection
from integrations.greptimedb.normalization import epoch_seconds, iso_from_epoch_seconds
from integrations.greptimedb.output_masking import (
    mask_tool_output,
    masked_tool_unavailable,
    unmask_tool_input,
)
from integrations.greptimedb.sql_builder import (
    ColumnInfo,
    LogColumns,
    build_logs_query,
    describe_records_to_columns,
    quote_qualified_name,
    resolve_log_columns,
    service_name_from_attributes,
    sql_payload_to_columns,
)
from integrations.greptimedb.time_window import resolve_time_window

SOURCE = "greptimedb_logs"
EVIDENCE_LABEL = "GreptimeDB Logs"
DEFAULT_LIMIT = 50
_ERROR_SEVERITIES = frozenset({"ERROR", "ERR", "FATAL", "CRITICAL", "CRIT"})
_ERROR_KEYWORDS = (
    "error",
    "fail",
    "exception",
    "traceback",
    "panic",
    "fatal",
    "timeout",
    "crash",
    "killed",
)
_TARGET_TRUNCATE_LEN = 80
_NOT_CONFIGURED = (
    "GreptimeDB is not configured. Run `opensre integrations setup greptimedb` "
    "or set GREPTIMEDB_URL."
)


def _as_keywords(value: Any) -> list[str]:
    """Accept a list of words, or a comma/newline separated string; order is kept."""
    if value is None:
        return []
    if isinstance(value, str):
        parts = [part.strip() for part in value.replace("\n", ",").split(",")]
    elif isinstance(value, (list, tuple)):
        parts = [str(part).strip() for part in value]
    else:
        parts = [str(value).strip()]
    seen: list[str] = []
    for part in parts:
        if part and part not in seen:
            seen.append(part)
    return seen


def _logs_extract_params(sources: dict[str, dict]) -> dict[str, Any]:
    gd = sources.get("greptimedb", {})
    return {
        **greptimedb_extract_params(sources),
        "_instances": instances_from_sources(sources),
        "time_range_minutes": gd.get("time_range_minutes", 60),
        "limit": DEFAULT_LIMIT,
        "greptimedb_backend": gd.get("_backend"),
    }


def _normalize_record(
    record: dict[str, Any], columns: LogColumns, types: dict[str, str]
) -> dict[str, Any]:
    """One log line in the canonical envelope the agent reads (ISO time, message, severity…)."""
    raw_time = record.get(columns.time)
    seconds = epoch_seconds(raw_time, types.get(columns.time, ""))
    timestamp = iso_from_epoch_seconds(seconds) if isinstance(seconds, (int, float)) else raw_time
    if isinstance(timestamp, datetime):
        timestamp = timestamp.astimezone(UTC).isoformat()
    severity = str(record.get(columns.severity) or "").strip().upper() if columns.severity else ""
    if columns.service:
        service = str(record.get(columns.service) or "")
    elif columns.service_json:
        # OTLP logs: the service lives in the resource attributes JSON.
        service = service_name_from_attributes(record.get(columns.service_json))
    else:
        service = ""
    return {
        "timestamp": timestamp,
        "message": str(
            record.get(columns.message, "") if record.get(columns.message) is not None else ""
        ),
        "severity": severity,
        "service": service,
        "trace_id": str(record.get(columns.trace_id) or "") if columns.trace_id else "",
        "host": str(record.get(columns.host) or "") if columns.host else "",
        "attributes": {key: value for key, value in record.items() if key not in columns.named},
    }


def _is_error(log: dict[str, Any]) -> bool:
    if log.get("severity") in _ERROR_SEVERITIES:
        return True
    message = str(log.get("message", "")).lower()
    return any(keyword in message for keyword in _ERROR_KEYWORDS)


def _normalize_logs(
    result: dict[str, Any],
    columns: LogColumns,
    column_info: list[ColumnInfo],
    *,
    table: str,
    service: str,
    limit: int,
    instance: str = "default",
    window: str = "",
) -> dict[str, Any]:
    types = {column.name: column.data_type for column in column_info}
    logs = [_normalize_record(record, columns, types) for record in result.get("records", [])]
    # The SQL path fetches one lookahead row past the limit, so a page that
    # filled the limit is known to be incomplete rather than merely full.
    received = len(logs)
    truncated = received > limit
    kept = logs[:limit]
    compacted_logs = compact_logs(kept, limit=limit)
    compacted_errors = compact_logs([log for log in kept if _is_error(log)], limit=min(30, limit))
    total = int(result.get("row_count", received))
    output: dict[str, Any] = {
        "source": SOURCE,
        "available": True,
        "instance": instance,
        "window": window,
        "table": table,
        "service": service,
        "logs": compacted_logs,
        "error_logs": compacted_errors,
        "total": total,
        "effective_limit": limit,
        "truncated": truncated,
        "columns": {
            "time": columns.time,
            "message": columns.message,
            "severity": columns.severity,
            "service": columns.service,
            "trace_id": columns.trace_id,
            "host": columns.host,
            "service_json": columns.service_json,
        },
    }
    if truncated:
        output["truncation_note"] = (
            f"more than {limit} logs match the window; showing {len(compacted_logs)} — narrow "
            "with service, severity or keywords, or raise `limit`"
        )
    else:
        summary = summarize_counts(total, len(compacted_logs), "logs")
        if summary:
            output["truncation_note"] = summary
    return cast(dict[str, Any], mask_tool_output(output))


def _instance_suffix(output: dict[str, Any]) -> str:
    """Cite the named instance unless it is the default one."""
    instance = str(output.get("instance") or "")
    return f" on instance {instance}" if instance and instance != "default" else ""


def _map_query_greptimedb_logs(
    evidence: dict[str, Any], output: dict[str, Any], _tool_input: dict[str, Any]
) -> None:
    """Cite how many log lines came back, how many were errors, and for which target."""
    if not output.get("available"):
        return
    logs = output.get("logs") or []
    if not logs:
        return
    total = int(output.get("total", len(logs)))
    label = f"{total}+" if output.get("truncated") else str(total)
    summary = f"{label} log(s)"
    error_count = len(output.get("error_logs") or [])
    if error_count:
        summary += f", {error_count} error(s)"
    target = output.get("service") or output.get("table")
    if target:
        summary += f" for {truncate(str(target), _TARGET_TRUNCATE_LEN)}"
    summary += _instance_suffix(output)
    evidence["greptimedb_logs"] = logs
    evidence["greptimedb_error_logs"] = output.get("error_logs") or []
    evidence["greptimedb_logs_table"] = output.get("table", "")
    record_evidence_entry(
        evidence, source="query_greptimedb_logs", label=EVIDENCE_LABEL, summary=summary
    )


_LOGS_ANTI_EXAMPLES = (
    "Do not call without a time-bounded question in mind; narrow with service, severity, keywords or trace_id.",
    "Do not use for metrics — use query_greptimedb_metrics.",
    "Do not paste SQL; this tool takes structured filters (raw SQL goes through query_greptimedb_sql).",
)


@tool(
    name="query_greptimedb_logs",
    display_name="GreptimeDB logs",
    source="greptimedb",
    side_effect_level=SideEffectLevel.READ_ONLY,
    concurrency_safe=True,
    tags=("logs", "observability"),
    description=(
        "Search GreptimeDB logs with structured filters (service, severity, keywords, trace id) "
        "over a time window. Columns are resolved from the table itself, so pass `table` only "
        "to search something other than the configured logs table."
    ),
    use_cases=[
        "Investigating application errors reported in a GreptimeDB-backed log table",
        "Pulling the error lines for one service around an incident window",
        "Following a trace id from a slow request to its log lines",
    ],
    anti_examples=list(_LOGS_ANTI_EXAMPLES),
    requires=[],
    input_schema={
        "type": "object",
        "properties": {
            "table": {
                "type": "string",
                "description": "Log table (optionally schema-qualified, e.g. logs.logs); defaults to the configured logs table.",
            },
            "service": {"type": "string", "description": "Exact service name filter"},
            "severity": {
                "type": "string",
                "description": "Severity filter, e.g. ERROR, WARN, INFO (matched case-insensitively)",
            },
            "keywords": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Words the message must contain (all of them, case-insensitive)",
            },
            "trace_id": {"type": "string", "description": "Trace id to follow"},
            "instance": {
                "type": "string",
                "description": "Named connection from GREPTIMEDB_INSTANCES (defaults to the first one); unknown names are refused",
            },
            "time_range_minutes": {
                "type": "integer",
                "default": 60,
                "description": "Relative window ending now; ignored when `start` is given",
            },
            "start": {
                "type": "string",
                "description": "Absolute window start, ISO-8601 (2026-12-08T14:05:00Z) or epoch seconds",
            },
            "end": {
                "type": "string",
                "description": "Absolute window end (default: now); requires `start`",
            },
            "limit": {"type": "integer", "default": DEFAULT_LIMIT},
        },
        "required": [],
    },
    injected_params=("_instances", "endpoint", "database", "timeout_seconds", "max_results"),
    is_available=greptimedb_available_or_backend,
    extract_params=_logs_extract_params,
    evidence_mapper=_map_query_greptimedb_logs,
)
def query_greptimedb_logs(
    table: str = "",
    service: str = "",
    severity: str = "",
    keywords: list[str] | str | None = None,
    trace_id: str = "",
    instance: str = "",
    time_range_minutes: int = 60,
    start: str = "",
    end: str = "",
    limit: int = DEFAULT_LIMIT,
    endpoint: str = "",
    database: str = "",
    username: str = "",
    password: str = "",
    timeout_seconds: float = DEFAULT_GREPTIMEDB_TIMEOUT_SECONDS,
    max_results: int = DEFAULT_GREPTIMEDB_MAX_RESULTS,
    _instances: Any = None,
    greptimedb_backend: Any = None,
    **_kwargs: Any,
) -> dict[str, Any]:
    """Search GreptimeDB logs with structured filters over a time window."""
    instance, table, service, severity, keywords, trace_id = unmask_tool_input(
        (instance, table, service, severity, keywords, trace_id)
    )
    words = _as_keywords(keywords)
    connection, instance_name, problem = resolve_connection(
        instance,
        _instances,
        default_connection(
            endpoint=endpoint,
            database=database,
            username=username,
            password=password,
            timeout_seconds=timeout_seconds,
            max_results=max_results,
        ),
    )
    if problem is not None:
        return masked_tool_unavailable(SOURCE, problem, logs=[])
    window = resolve_time_window(time_range_minutes, start, end)
    if isinstance(window, str):
        return masked_tool_unavailable(SOURCE, window, logs=[])
    config = GreptimeDBConfig(**connection)
    effective_limit = clamp_limit(limit, config.max_results)

    if greptimedb_backend is not None:
        backend_result = cast(
            "dict[str, Any]",
            greptimedb_backend.query_logs(
                table=table,
                service=service,
                severity=severity,
                keywords=words,
                trace_id=trace_id,
                time_range_minutes=time_range_minutes,
                limit=effective_limit,
            ),
        )
        fallback_columns = LogColumns(
            time="time",
            message="message",
            severity="severity",
            service="service_name",
            trace_id="trace_id",
        )
        return _normalize_logs(
            backend_result,
            fallback_columns,
            [
                ColumnInfo(name=name)
                for name in ("time", "message", "severity", "service_name", "trace_id")
            ],
            table=table or str(connection.get("logs_table") or DEFAULT_GREPTIMEDB_LOGS_TABLE),
            service=service,
            limit=effective_limit,
            instance=instance_name,
        )

    conflict = config.auth_conflict()
    if not config.is_configured or conflict:
        return masked_tool_unavailable(SOURCE, conflict or _NOT_CONFIGURED, logs=[])
    # Explicit table → the selected instance's configured table → the vendor default.
    table = (table or "").strip() or str(
        connection.get("logs_table") or DEFAULT_GREPTIMEDB_LOGS_TABLE
    )
    try:
        qualified_table = quote_qualified_name(table)
    except ValueError as exc:
        # Refused here, before any request: a model-supplied name is never SQL syntax.
        return masked_tool_unavailable(SOURCE, f"Invalid table name: {exc}", logs=[], table=table)

    with GreptimeDBClient(config) as client:
        described = client.sql(f"DESCRIBE {qualified_table}")
        if not described["success"]:
            return masked_tool_unavailable(
                SOURCE,
                f"Could not describe log table {table}: {described['error']}",
                logs=[],
                table=table,
            )
        try:
            columns = resolve_log_columns(describe_records_to_columns(described["records"]))
        except ValueError as exc:
            return masked_tool_unavailable(
                SOURCE, f"{table} does not look like a log table: {exc}", logs=[], table=table
            )
        try:
            statement = build_logs_query(
                table,
                columns,
                start=window.start,
                end=window.end,
                service=service,
                severity=severity,
                keywords=words,
                trace_id=trace_id,
                limit=effective_limit + 1,  # one lookahead row marks a full page as truncated
            )
        except ValueError as exc:
            # UnsupportedFilter: the table cannot express a requested filter.
            return masked_tool_unavailable(SOURCE, str(exc), logs=[], table=table)
        result = client.sql(statement)

    if not result["success"]:
        return masked_tool_unavailable(SOURCE, result["error"], logs=[], table=table)
    return _normalize_logs(
        result,
        columns,
        sql_payload_to_columns(result["column_schemas"]),
        table=table,
        service=service,
        limit=effective_limit,
        instance=instance_name,
        window=window.describe(),
    )


__all__ = [
    "EVIDENCE_LABEL",
    "SOURCE",
    "query_greptimedb_logs",
]
