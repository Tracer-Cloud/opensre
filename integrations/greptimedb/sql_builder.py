"""Build read-only SQL for GreptimeDB from structured tool arguments.

GreptimeDB's HTTP SQL endpoint takes no bind parameters, so every value that
reaches a statement is quoted here: identifiers as double-quoted parts (a
``schema.table`` name is split and each part quoted), strings with single quotes
doubled. Tools never paste model text into SQL unquoted.

Column names differ between GreptimeDB releases and custom pipelines, so the log
tool does not hardcode them: it resolves them from ``DESCRIBE <table>`` (which
exposes each column's semantic type) and falls back to conventional names.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from integrations.greptimedb.normalization import is_timestamp_type

_UNQUOTED_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*$")
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
_TIME_CANDIDATES = (
    "time",
    "timestamp",
    "ts",
    "greptime_timestamp",
    "date",
    "event_time",
    "observed_time",
)
_MESSAGE_CANDIDATES = (
    "message",
    "content",
    "msg",
    "log",
    "body",
    "event",
    "line",
    "text",
    "fields",
)
_SEVERITY_CANDIDATES = (
    "severity",
    "severity_text",
    "level",
    "log_level",
    "severity_level",
    "loglevel",
)
_SERVICE_CANDIDATES = (
    "service_name",
    "service",
    "service.name",
    "app",
    "application",
    "app_name",
    "job",
)
_TRACE_CANDIDATES = ("trace_id", "traceid", "trace.id", "traceid", "trace")
_HOST_CANDIDATES = ("host", "hostname", "host_name", "host.name", "node_name", "pod_name")
#: OTLP log tables carry no service column: ``service.name`` lives in the
#: resource attributes JSON (GreptimeDB's ``opentelemetry_logs``).
_SERVICE_JSON_CANDIDATES = ("resource_attributes", "log_attributes", "resource")
SERVICE_NAME_JSON_KEY = "service.name"
SERVICE_NAME_JSON_PATH = '$."service.name"'
_TRACE_ID_CANDIDATES = ("trace_id", "traceid", "trace.id", "trace")
_SPAN_ID_CANDIDATES = ("span_id", "spanid", "span.id")
_PARENT_CANDIDATES = ("parent_span_id", "parent_spanid", "parent_span_id", "parent_id")
_SPAN_NAME_CANDIDATES = ("span_name", "name", "operation_name", "operation", "span.name")
_DURATION_CANDIDATES = (
    "duration_nano",
    "duration_nanoseconds",
    "duration_ns",
    "duration",
    "duration_ms",
    "duration_milliseconds",
    "duration_microseconds",
    "duration_us",
    "duration_seconds",
    "elapsed_nano",
)
_STATUS_CANDIDATES = (
    "span_status_code",  # GreptimeDB's native OTLP traces column (v1.x)
    "status_code",
    "status",
    "span_status",
    "span_status_message",
    "status_message",
    "error",
    "is_error",
    "has_error",
)

#: Severity words a tool caller may pass, mapped to the spellings logs carry.
SEVERITY_ALIASES: dict[str, tuple[str, ...]] = {
    "error": ("error", "err", "fatal", "critical", "crit"),
    "fatal": ("fatal", "critical", "crit", "error", "err"),
    "critical": ("critical", "crit", "fatal", "error", "err"),
    "warn": ("warn", "warning"),
    "warning": ("warn", "warning"),
    "info": ("info", "information"),
    "debug": ("debug",),
    "trace": ("trace",),
}

_IDENTIFIER_PARTS_MAX = 3


def quote_identifier(name: str) -> str:
    """Double-quote one identifier; embedded quotes are doubled.

    Column names reach here from ``DESCRIBE`` output, so a quote inside one is
    a legitimate (if unusual) character and is escaped rather than refused.
    Model-supplied *table* names go through :func:`quote_qualified_name`, which
    validates the whole name first.
    """
    text = name.strip()
    if not text:
        raise ValueError("identifier is empty")
    if _CONTROL_CHARS.search(text):
        raise ValueError(f"identifier {name!r} contains control characters")
    return '"' + text.replace('"', '""') + '"'


def parse_qualified_name(name: str) -> list[tuple[str, bool]]:
    """Split ``[catalog.][schema.]table`` into ``(part, was_quoted)`` pairs.

    Each part is either a plain identifier (letters, digits, ``_``, ``$``) or a
    double-quoted part with ``""`` escapes. Anything else — a stray or
    unbalanced quote, an empty part, whitespace, punctuation such as ``;`` or
    parentheses, or more than three parts — is refused, so a model-supplied
    name can never become SQL syntax.
    """
    text = name.strip()
    if not text:
        raise ValueError("table name is empty")
    if _CONTROL_CHARS.search(text):
        raise ValueError(f"table name {name!r} contains control characters")
    parts: list[tuple[str, bool]] = []
    buffer: list[str] = []
    in_quotes = False
    quoted_part = False
    i = 0
    while i < len(text):
        ch = text[i]
        if in_quotes:
            if ch == '"':
                if i + 1 < len(text) and text[i + 1] == '"':
                    buffer.append('"')
                    i += 2
                    continue
                in_quotes = False
            else:
                buffer.append(ch)
        elif ch == '"':
            if buffer:
                raise ValueError(f"unexpected quote inside table name {name!r}")
            in_quotes = True
            quoted_part = True
        elif ch == ".":
            parts.append(("".join(buffer), quoted_part))
            buffer = []
            quoted_part = False
        elif ch in "'`;()" or ch.isspace():
            raise ValueError(f"unexpected {ch!r} in table name {name!r}")
        else:
            buffer.append(ch)
        i += 1
    if in_quotes:
        raise ValueError(f"unbalanced quote in table name {name!r}")
    parts.append(("".join(buffer), quoted_part))
    if len(parts) > _IDENTIFIER_PARTS_MAX:
        raise ValueError(f"table name {name!r} must be table, schema.table or catalog.schema.table")
    validated: list[tuple[str, bool]] = []
    for part, was_quoted in parts:
        if not part:
            raise ValueError(f"empty part in table name {name!r}")
        if not was_quoted and not _UNQUOTED_IDENTIFIER.match(part):
            raise ValueError(f"invalid identifier {part!r} in table name {name!r}")
        validated.append((part, was_quoted))
    return validated


def quote_qualified_name(name: str) -> str:
    """Quote a ``catalog.schema.table`` (or shorter) name part by part, or refuse it."""
    return ".".join(quote_identifier(part) for part, _quoted in parse_qualified_name(name))


def quote_string(value: Any) -> str:
    """Single-quote a string literal; embedded quotes are doubled."""
    return "'" + str(value).replace("'", "''") + "'"


@dataclass(frozen=True)
class ColumnInfo:
    """One ``DESCRIBE`` row: name, SQL type, and GreptimeDB's semantic type."""

    name: str
    data_type: str = ""
    semantic_type: str = ""


@dataclass(frozen=True)
class LogColumns:
    """The columns a log table is read through."""

    time: str
    message: str
    severity: str | None = None
    service: str | None = None
    trace_id: str | None = None
    host: str | None = None
    service_json: str | None = None
    """A JSON attributes column holding ``service.name`` when the table has no service column."""

    @property
    def named(self) -> tuple[str, ...]:
        """Every column this mapping reads, for stripping them out of ``attributes``."""
        return tuple(
            name
            for name in (
                self.time,
                self.message,
                self.severity,
                self.service,
                self.trace_id,
                self.host,
            )
            if name
        )


def describe_records_to_columns(records: list[dict[str, Any]]) -> list[ColumnInfo]:
    """``DESCRIBE`` renders as ``Column | Type | Key | Null | Default | Semantic Type`` rows."""
    columns: list[ColumnInfo] = []
    for record in records:
        name = str(record.get("Column", "")).strip()
        if name:
            columns.append(
                ColumnInfo(
                    name=name,
                    data_type=str(record.get("Type", "")).strip(),
                    semantic_type=str(record.get("Semantic Type", "")).strip().upper(),
                )
            )
    return columns


def sql_payload_to_columns(column_schemas: list[dict[str, str]]) -> list[ColumnInfo]:
    return [ColumnInfo(name=c["name"], data_type=c["data_type"]) for c in column_schemas]


def _first_match(columns: list[ColumnInfo], candidates: tuple[str, ...]) -> str | None:
    by_lower = {column.name.lower(): column.name for column in columns}
    for candidate in candidates:
        found = by_lower.get(candidate)
        if found is not None:
            return found
    return None


def resolve_time_column(columns: list[ColumnInfo]) -> str | None:
    """The column a time filter applies to.

    GreptimeDB's designated time index (semantic type ``TIMESTAMP``) wins over
    any other timestamp-valued column: a table may carry ``ingested_at`` as a
    plain field before ``event_time``, and filtering on ingestion time would
    misplace delayed or backfilled telemetry. A timestamp *typed* column is the
    fallback for tables without semantic types (older releases), then a
    conventional name.
    """
    by_semantic = next((c.name for c in columns if c.semantic_type == "TIMESTAMP"), None)
    if by_semantic:
        return by_semantic
    by_type = next((c.name for c in columns if is_timestamp_type(c.data_type)), None)
    return by_type or _first_match(columns, _TIME_CANDIDATES)


def resolve_log_columns(columns: list[ColumnInfo]) -> LogColumns:
    """Pick the time/message/severity/service/trace/host columns of a log table.

    The time column is whichever one carries a timestamp type (semantic type
    ``TIMESTAMP`` or a ``Timestamp*`` SQL type); the message column is the first
    conventional name, else the first string field. Everything else is matched
    by name only — guessing a severity or service column would mislabel logs.
    """
    time_column = resolve_time_column(columns)
    if time_column is None:
        raise ValueError("the table has no timestamp column to bound the search by")

    message_column = _first_match(columns, _MESSAGE_CANDIDATES)
    if message_column is None:
        string_fields = [
            column.name
            for column in columns
            if column.name != time_column
            and column.data_type.lower() == "string"
            and column.semantic_type in ("", "FIELD")
        ]
        message_column = string_fields[0] if string_fields else ""
    if not message_column:
        raise ValueError("the table has no message column to read log lines from")

    service_column = _first_match(columns, _SERVICE_CANDIDATES)
    return LogColumns(
        time=time_column,
        message=message_column,
        severity=_first_match(columns, _SEVERITY_CANDIDATES),
        service=service_column,
        trace_id=_first_match(columns, _TRACE_CANDIDATES),
        host=_first_match(columns, _HOST_CANDIDATES),
        # Only needed when there is no dedicated service column (OTLP logs);
        # resource attributes win over log attributes regardless of column order.
        service_json=_first_json_service_column(columns) if not service_column else None,
    )


def _first_json_service_column(columns: list[ColumnInfo]) -> str | None:
    by_lower = {column.name.lower(): column for column in columns}
    for candidate in _SERVICE_JSON_CANDIDATES:
        column = by_lower.get(candidate)
        if column is not None and column.data_type.lower().startswith("json"):
            return column.name
    return None


def service_name_from_attributes(attributes: Any) -> str:
    """``service.name`` from a JSON attributes value (object or JSON text); ``""`` when absent."""
    if isinstance(attributes, str):
        try:
            attributes = json.loads(attributes)
        except ValueError:
            return ""
    if isinstance(attributes, dict):
        value = attributes.get(SERVICE_NAME_JSON_KEY)
        return str(value) if value is not None else ""
    return ""


@dataclass(frozen=True)
class TraceColumns:
    """The columns a spans table is read through."""

    time: str
    trace_id: str
    span_id: str | None = None
    parent_span_id: str | None = None
    service: str | None = None
    span_name: str | None = None
    duration: str | None = None
    status: str | None = None


def resolve_trace_columns(columns: list[ColumnInfo]) -> TraceColumns:
    """Pick the time/trace-id/span columns of a spans table by conventional names."""
    time_column = resolve_time_column(columns)
    if time_column is None:
        raise ValueError("the table has no timestamp column to bound the search by")
    trace_column = _first_match(columns, _TRACE_ID_CANDIDATES)
    if trace_column is None:
        raise ValueError("the table has no trace_id column to group spans by")
    return TraceColumns(
        time=time_column,
        trace_id=trace_column,
        span_id=_first_match(columns, _SPAN_ID_CANDIDATES),
        parent_span_id=_first_match(columns, _PARENT_CANDIDATES),
        service=_first_match(columns, _SERVICE_CANDIDATES),
        span_name=_first_match(columns, _SPAN_NAME_CANDIDATES),
        duration=_first_match(columns, _DURATION_CANDIDATES),
        status=_first_match(columns, _STATUS_CANDIDATES),
    )


#: Divisors turning a duration column's value into milliseconds, by name hint.
_DURATION_DIVISORS: tuple[tuple[str, float], ...] = (
    ("nano", 1_000_000.0),
    ("_ns", 1_000_000.0),
    ("micro", 1_000.0),
    ("_us", 1_000.0),
    ("milli", 1.0),
    ("_ms", 1.0),
    ("sec", 0.001),
)


def duration_to_milliseconds(value: Any, column_name: str) -> float | None:
    """A duration in milliseconds, inferring the unit from the column name (nanoseconds by default)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    lowered = column_name.lower()
    divisor = next((d for hint, d in _DURATION_DIVISORS if hint in lowered), 1_000_000.0)
    return float(value) / divisor


def build_traces_query(
    table: str,
    columns: TraceColumns,
    *,
    start: datetime,
    end: datetime | None = None,
    trace_id: str = "",
    service: str = "",
    span_name: str = "",
    limit: int = 100,
) -> str:
    """A time-bounded ``SELECT *`` over a spans table; newest spans first.

    A filter whose column the table lacks is an error (:class:`UnsupportedFilter`)
    rather than a silently broader search.
    """
    if service and not columns.service:
        raise UnsupportedFilter("service", table)
    if span_name and not columns.span_name:
        raise UnsupportedFilter("span_name", table)
    clauses = time_bounds_clause(columns.time, start, end)
    if trace_id:
        clauses.append(f"{quote_identifier(columns.trace_id)} = {quote_string(trace_id)}")
    if service and columns.service:
        clauses.append(f"{quote_identifier(columns.service)} = {quote_string(service)}")
    if span_name and columns.span_name:
        clauses.append(
            f"lower({quote_identifier(columns.span_name)}) LIKE lower({quote_string(f'%{span_name}%')})"
        )
    where = " AND ".join(clauses)
    order = quote_identifier(columns.time)
    return (
        f"SELECT * FROM {quote_qualified_name(table)} WHERE {where} "
        f"ORDER BY {order} DESC LIMIT {max(int(limit), 1)}"
    )


def time_bounds_clause(time_column: str, start: datetime, end: datetime | None) -> list[str]:
    """``time >= start [AND time < end]``: the lower bound alone would pull in later telemetry."""
    clauses = [f"{quote_identifier(time_column)} >= {quote_string(utc_timestamp(start))}"]
    if end is not None:
        clauses.append(f"{quote_identifier(time_column)} < {quote_string(utc_timestamp(end))}")
    return clauses


def severity_values(severity: str) -> tuple[str, ...]:
    """Lower-cased spellings a severity filter matches (``error`` also matches ``fatal``)."""
    key = severity.strip().lower()
    return SEVERITY_ALIASES.get(key, (key,))


def utc_timestamp(moment: datetime) -> str:
    """``YYYY-MM-DD HH:MM:SS[.ffffff]`` in UTC — the literal form GreptimeDB compares timestamps against.

    Fractional seconds are kept: a half-open window such as
    ``14:05:00.100``–``14:05:00.900`` would otherwise collapse to
    ``>= '14:05:00' AND < '14:05:00'`` and match nothing.
    """
    moment = moment.astimezone(UTC)
    text = moment.strftime("%Y-%m-%d %H:%M:%S")
    return f"{text}.{moment.microsecond:06d}" if moment.microsecond else text


class UnsupportedFilter(ValueError):
    """A filter the table cannot express; raised instead of silently broadening the search."""

    def __init__(self, column_role: str, table: str) -> None:
        super().__init__(
            f"the table {table!r} has no {column_role} column, so the `{column_role}` filter cannot be "
            f"applied; drop that filter or query the table with query_greptimedb_sql"
        )


def build_logs_query(
    table: str,
    columns: LogColumns,
    *,
    start: datetime,
    end: datetime | None = None,
    service: str = "",
    severity: str = "",
    keywords: list[str] | tuple[str, ...] = (),
    trace_id: str = "",
    limit: int = 50,
) -> str:
    """A time-bounded ``SELECT *`` with every filter quoted; newest rows first.

    A filter whose column the table lacks is an error (:class:`UnsupportedFilter`)
    rather than a silently broader search — the evidence would otherwise cite the
    requested service while listing every service's logs.
    """
    if severity and not columns.severity:
        raise UnsupportedFilter("severity", table)
    if service and not columns.service and not columns.service_json:
        raise UnsupportedFilter("service", table)
    if trace_id and not columns.trace_id:
        raise UnsupportedFilter("trace_id", table)
    clauses = time_bounds_clause(columns.time, start, end)
    if severity and columns.severity:
        values = ", ".join(quote_string(value) for value in severity_values(severity))
        clauses.append(f"lower({quote_identifier(columns.severity)}) IN ({values})")
    if service and columns.service:
        clauses.append(f"{quote_identifier(columns.service)} = {quote_string(service)}")
    elif service and columns.service_json:
        # OTLP logs: the service lives in the resource attributes JSON.
        clauses.append(
            f"json_get_string({quote_identifier(columns.service_json)}, "
            f"{quote_string(SERVICE_NAME_JSON_PATH)}) = {quote_string(service)}"
        )
    if trace_id and columns.trace_id:
        clauses.append(f"{quote_identifier(columns.trace_id)} = {quote_string(trace_id)}")
    keywords = [keyword.strip() for keyword in keywords if keyword and keyword.strip()]
    if keywords and columns.message:
        message = quote_identifier(columns.message)
        pattern_clauses = [
            f"lower({message}) LIKE lower({quote_string(f'%{keyword}%')})" for keyword in keywords
        ]
        clauses.append("(" + " AND ".join(pattern_clauses) + ")")
    where = " AND ".join(clauses)
    order = quote_identifier(columns.time)
    return (
        f"SELECT * FROM {quote_qualified_name(table)} WHERE {where} "
        f"ORDER BY {order} DESC LIMIT {max(int(limit), 1)}"
    )


__all__ = [
    "SEVERITY_ALIASES",
    "ColumnInfo",
    "LogColumns",
    "TraceColumns",
    "UnsupportedFilter",
    "build_logs_query",
    "build_traces_query",
    "duration_to_milliseconds",
    "describe_records_to_columns",
    "parse_qualified_name",
    "quote_identifier",
    "quote_qualified_name",
    "quote_string",
    "resolve_log_columns",
    "resolve_time_column",
    "resolve_trace_columns",
    "service_name_from_attributes",
    "severity_values",
    "sql_payload_to_columns",
    "utc_timestamp",
]
