"""GreptimeDB trace search tool.

Reads a spans table (the OTLP ``opentelemetry_trace`` table by default) through
the columns ``DESCRIBE`` reveals, groups the spans by trace, and returns each
trace with its root span, span count, duration, and error flag.
"""

from __future__ import annotations

from typing import Any, cast

from core.domain.types.evidence import record_evidence_entry
from core.tool import SideEffectLevel
from core.tool_framework import tool
from infrastructure.text.truncation import truncate
from integrations.greptimedb.availability import greptimedb_available_or_backend
from integrations.greptimedb.client import GreptimeDBClient, time_bounds
from integrations.greptimedb.config import (
    DEFAULT_GREPTIMEDB_MAX_RESULTS,
    DEFAULT_GREPTIMEDB_TIMEOUT_SECONDS,
    DEFAULT_GREPTIMEDB_TRACES_TABLE,
    GreptimeDBConfig,
    clamp_limit,
    greptimedb_extract_params,
)
from integrations.greptimedb.normalization import epoch_seconds, iso_from_epoch_seconds
from integrations.greptimedb.output_masking import mask_tool_output, masked_tool_unavailable
from integrations.greptimedb.sql_builder import (
    ColumnInfo,
    TraceColumns,
    build_traces_query,
    describe_records_to_columns,
    duration_to_milliseconds,
    quote_qualified_name,
    resolve_trace_columns,
    sql_payload_to_columns,
)

SOURCE = "greptimedb_traces"
EVIDENCE_LABEL = "GreptimeDB Traces"
DEFAULT_LIMIT = 100
_TARGET_TRUNCATE_LEN = 80
_ERROR_STATUS_WORDS = ("error", "2", "failed", "failure", "exception")
_NOT_CONFIGURED = (
    "GreptimeDB is not configured. Run `opensre integrations setup greptimedb` "
    "or set GREPTIMEDB_URL."
)


def _traces_extract_params(sources: dict[str, dict]) -> dict[str, Any]:
    gd = sources.get("greptimedb", {})
    return {
        **greptimedb_extract_params(sources),
        "table": str(gd.get("traces_table") or DEFAULT_GREPTIMEDB_TRACES_TABLE).strip(),
        "time_range_minutes": gd.get("time_range_minutes", 60),
        "limit": DEFAULT_LIMIT,
        "greptimedb_backend": gd.get("_traces_backend"),
    }


def _is_error(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return int(value) == 2  # OTel StatusCode.ERROR
    text = str(value or "").strip().lower()
    return bool(text) and any(word == text or word in text for word in _ERROR_STATUS_WORDS)


_ROOT_PARENT_IDS: frozenset[str] = frozenset({"", "0" * 16, "0" * 32})
"""Parent ids that mark a root span: empty, or the all-zero id some exporters write."""


def _is_root_parent(parent_span_id: str | None, parent_known: bool) -> bool:
    """A root is a *known* parent id that is null, empty, or the all-zero id some exporters write.

    ``parent_known=False`` (the table has no parent-span column) can never mark a root.
    """
    if not parent_known:
        return False
    if parent_span_id is None:
        return True
    return parent_span_id.strip().lower() in _ROOT_PARENT_IDS


def _span(record: dict[str, Any], columns: TraceColumns, types: dict[str, str]) -> dict[str, Any]:
    seconds = epoch_seconds(record.get(columns.time), types.get(columns.time, ""))
    duration_ms = (
        duration_to_milliseconds(record.get(columns.duration), columns.duration)
        if columns.duration
        else None
    )
    raw_parent = record.get(columns.parent_span_id) if columns.parent_span_id else None
    return {
        "span_id": str(record.get(columns.span_id) or "") if columns.span_id else "",
        # Null for a root (OTLP: ``parent_span_id IS NULL``); ``parent_known`` says
        # whether the table can tell a root from a child at all.
        "parent_span_id": str(raw_parent) if raw_parent is not None else None,
        "parent_known": columns.parent_span_id is not None,
        "name": str(record.get(columns.span_name) or "") if columns.span_name else "",
        "service": str(record.get(columns.service) or "") if columns.service else "",
        "start": iso_from_epoch_seconds(seconds)
        if isinstance(seconds, (int, float))
        else record.get(columns.time),
        "duration_ms": duration_ms,
        "status": str(record.get(columns.status) or "") if columns.status else "",
        "error": _is_error(record.get(columns.status)) if columns.status else False,
    }


def group_spans_into_traces(
    records: list[dict[str, Any]], columns: TraceColumns, types: dict[str, str], limit: int
) -> list[dict[str, Any]]:
    """One entry per trace id, newest traces first, each capped at *limit* spans."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for record in records:
        key = str(record.get(columns.trace_id) or "")
        grouped.setdefault(key, []).append(_span(record, columns, types))

    traces: list[dict[str, Any]] = []
    for trace_id, spans in grouped.items():
        spans = sorted(spans, key=lambda span: str(span["start"]))[:limit]
        # Root-derived fields are only known when the root span itself was
        # returned: a service filter (or the row cap) can leave only children,
        # and the earliest child is not the root.
        # A root is inferred only from a known parent id: a service filter (or the
        # row cap) can leave only children, and a table without a parent-span column
        # cannot tell a root from a child — the earliest span is never assumed.
        roots = [
            span for span in spans if _is_root_parent(span["parent_span_id"], span["parent_known"])
        ]
        root = roots[0] if roots else None
        error = any(span["error"] for span in spans)
        trace: dict[str, Any] = {
            "trace_id": trace_id,
            "service": root["service"] if root else None,
            "root_span": root["name"] if root else None,
            "start": spans[0]["start"],
            "duration_ms": root["duration_ms"] if root else None,
            "span_count": len(spans),
            "root_observed": root is not None,
            "error": error,
            "spans": spans,
        }
        if root is None:
            trace["note"] = (
                "the table has no parent-span column; root fields are unknown"
                if columns.parent_span_id is None
                else "root span not in the result (filtered or truncated); root fields are unknown"
            )
        traces.append(trace)
    traces.sort(key=lambda trace: str(trace["start"]), reverse=True)
    return traces[:limit]


def _normalize_traces(
    result: dict[str, Any],
    columns: TraceColumns,
    column_info: list[ColumnInfo],
    *,
    table: str,
    limit: int,
) -> dict[str, Any]:
    types = {column.name: column.data_type for column in column_info}
    traces = group_spans_into_traces(result.get("records", []), columns, types, limit)
    output: dict[str, Any] = {
        "source": SOURCE,
        "available": True,
        "table": table,
        "traces": traces,
        "trace_count": len(traces),
        "span_count": sum(trace["span_count"] for trace in traces),
        "total_spans": int(result.get("row_count", 0)),
        "effective_limit": limit,
        "columns": {
            "time": columns.time,
            "trace_id": columns.trace_id,
            "span_name": columns.span_name,
            "service": columns.service,
            "duration": columns.duration,
            "status": columns.status,
        },
    }
    if not traces:
        output["message"] = "No spans matched in the window; widen the time range or drop filters."
    elif int(result.get("row_count", 0)) >= limit:
        output["truncation_note"] = (
            f"span rows hit the limit of {limit}; traces with more spans are incomplete"
        )
    return cast(dict[str, Any], mask_tool_output(output))


def _map_query_greptimedb_traces(
    evidence: dict[str, Any], output: dict[str, Any], tool_input: dict[str, Any]
) -> None:
    if not output.get("available"):
        return
    traces = output.get("traces") or []
    if not traces:
        return
    errors = sum(1 for trace in traces if trace.get("error"))
    summary = f"{len(traces)} trace(s), {output.get('span_count', 0)} span(s)"
    if errors:
        summary += f", {errors} with errors"
    target = (tool_input.get("service") or tool_input.get("trace_id") or "") if tool_input else ""
    if target:
        # The citation is model input too: mask the raw filter the model passed.
        summary += f" for {truncate(str(mask_tool_output(str(target))), _TARGET_TRUNCATE_LEN)}"
    evidence["greptimedb_traces"] = traces
    evidence["greptimedb_traces_table"] = output.get("table", "")
    record_evidence_entry(
        evidence, source="query_greptimedb_traces", label=EVIDENCE_LABEL, summary=summary
    )


_TRACES_ANTI_EXAMPLES = (
    "Do not use for log lines — use query_greptimedb_logs with the trace_id you found here.",
    "Do not guess the spans table; list_greptimedb_tables shows the tables in the traces/opentelemetry schema.",
    "Do not query a whole day of spans at once; start with the incident window and a service or trace_id.",
)


@tool(
    name="query_greptimedb_traces",
    display_name="GreptimeDB traces",
    source="greptimedb",
    side_effect_level=SideEffectLevel.READ_ONLY,
    concurrency_safe=True,
    tags=("traces", "observability"),
    description=(
        "Search GreptimeDB spans (OTLP traces) by service, trace id, or span name over a time "
        "window; returns traces grouped with root span, span count, duration, and error flag "
        "(root fields are null when the root span itself was not returned, e.g. under a service filter)."
    ),
    use_cases=[
        "Finding the failing or slow spans of a service during an incident",
        "Following one trace id through every service it touched",
        "Checking which spans errored around a deploy",
    ],
    anti_examples=list(_TRACES_ANTI_EXAMPLES),
    requires=[],
    input_schema={
        "type": "object",
        "properties": {
            "table": {
                "type": "string",
                "description": "Spans table (optionally schema-qualified); defaults to the configured traces table.",
            },
            "service": {"type": "string", "description": "Exact service name filter"},
            "trace_id": {"type": "string", "description": "Trace id to follow"},
            "span_name": {
                "type": "string",
                "description": "Substring match on the span/operation name",
            },
            "time_range_minutes": {"type": "integer", "default": 60},
            "limit": {
                "type": "integer",
                "default": DEFAULT_LIMIT,
                "description": "Max spans per trace and max traces",
            },
        },
        "required": [],
    },
    injected_params=("endpoint", "database", "timeout_seconds", "max_results"),
    is_available=greptimedb_available_or_backend,
    extract_params=_traces_extract_params,
    evidence_mapper=_map_query_greptimedb_traces,
)
def query_greptimedb_traces(
    table: str = "",
    service: str = "",
    trace_id: str = "",
    span_name: str = "",
    time_range_minutes: int = 60,
    limit: int = DEFAULT_LIMIT,
    endpoint: str = "",
    database: str = "",
    username: str = "",
    password: str = "",
    timeout_seconds: float = DEFAULT_GREPTIMEDB_TIMEOUT_SECONDS,
    max_results: int = DEFAULT_GREPTIMEDB_MAX_RESULTS,
    greptimedb_backend: Any = None,
    **_kwargs: Any,
) -> dict[str, Any]:
    """Search GreptimeDB spans by service, trace id, or span name over a time window."""
    effective_limit = clamp_limit(limit, max_results)
    table = (table or "").strip() or DEFAULT_GREPTIMEDB_TRACES_TABLE
    if greptimedb_backend is not None:
        backend_result = cast(
            "dict[str, Any]",
            greptimedb_backend.query_traces(
                table=table,
                service=service,
                trace_id=trace_id,
                span_name=span_name,
                time_range_minutes=time_range_minutes,
                limit=effective_limit,
            ),
        )
        fallback = TraceColumns(
            time="start_time",
            trace_id="trace_id",
            span_id="span_id",
            parent_span_id="parent_span_id",
            service="service_name",
            span_name="span_name",
            duration="duration_nano",
            status="status_code",
        )
        return _normalize_traces(
            backend_result,
            fallback,
            [
                ColumnInfo(name=name)
                for name in (
                    "start_time",
                    "trace_id",
                    "span_id",
                    "parent_span_id",
                    "service_name",
                    "span_name",
                    "duration_nano",
                    "status_code",
                )
            ],
            table=table,
            limit=effective_limit,
        )

    config = GreptimeDBConfig(
        endpoint=endpoint,
        database=database,
        username=username,
        password=password,
        timeout_seconds=timeout_seconds,
        max_results=max_results,
    )
    conflict = config.auth_conflict()
    if not config.is_configured or conflict:
        return masked_tool_unavailable(SOURCE, conflict or _NOT_CONFIGURED, traces=[])
    try:
        qualified_table = quote_qualified_name(table)
    except ValueError as exc:
        # Refused here, before any request: a model-supplied name is never SQL syntax.
        return masked_tool_unavailable(SOURCE, f"Invalid table name: {exc}", traces=[], table=table)

    with GreptimeDBClient(config) as client:
        described = client.sql(f"DESCRIBE {qualified_table}")
        if not described["success"]:
            return masked_tool_unavailable(
                SOURCE,
                f"Could not describe spans table {table}: {described['error']}",
                traces=[],
                table=table,
            )
        try:
            columns = resolve_trace_columns(describe_records_to_columns(described["records"]))
        except ValueError as exc:
            return masked_tool_unavailable(
                SOURCE, f"{table} does not look like a spans table: {exc}", traces=[], table=table
            )
        start, _ = time_bounds(time_range_minutes)
        try:
            statement = build_traces_query(
                table,
                columns,
                start=start,
                trace_id=trace_id,
                service=service,
                span_name=span_name,
                limit=effective_limit,
            )
        except ValueError as exc:
            # UnsupportedFilter: the table cannot express a requested filter.
            return masked_tool_unavailable(SOURCE, str(exc), traces=[], table=table)
        result = client.sql(statement)
    if not result["success"]:
        return masked_tool_unavailable(SOURCE, result["error"], traces=[], table=table)
    return _normalize_traces(
        result,
        columns,
        sql_payload_to_columns(result["column_schemas"]),
        table=table,
        limit=effective_limit,
    )


__all__ = ["EVIDENCE_LABEL", "SOURCE", "query_greptimedb_traces"]
