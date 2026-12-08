"""SQL construction for the GreptimeDB tools: quoting and log-column resolution."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from integrations.greptimedb.sql_builder import (
    ColumnInfo,
    UnsupportedFilter,
    build_logs_query,
    build_traces_query,
    describe_records_to_columns,
    parse_qualified_name,
    quote_identifier,
    quote_qualified_name,
    quote_string,
    resolve_log_columns,
    resolve_time_column,
    resolve_trace_columns,
    service_name_from_attributes,
    severity_values,
    utc_timestamp,
)
from integrations.greptimedb.time_window import TimeWindow, resolve_time_window

_START = datetime(2026, 11, 29, 14, 0, tzinfo=UTC)


def test_identifiers_and_strings_are_quoted() -> None:
    assert quote_identifier("time") == '"time"'
    assert quote_identifier('we"ird') == '"we""ird"'
    assert quote_string("it's") == "'it''s'"
    assert quote_string(500) == "'500'"
    with pytest.raises(ValueError):
        quote_identifier("  ")
    with pytest.raises(ValueError):
        quote_identifier("bad\x00name")


def test_qualified_names_are_parsed_and_each_part_quoted() -> None:
    assert quote_qualified_name("logs") == '"logs"'
    assert quote_qualified_name("logs.logs") == '"logs"."logs"'
    assert quote_qualified_name("greptime.public.app_logs") == '"greptime"."public"."app_logs"'
    assert quote_qualified_name('"logs".app_logs') == '"logs"."app_logs"'
    assert (
        quote_qualified_name('"my schema"."odd ""table"" name"')
        == '"my schema"."odd ""table"" name"'
    )
    assert parse_qualified_name("a.b.c") == [("a", False), ("b", False), ("c", False)]
    assert parse_qualified_name('"a b"') == [("a b", True)]


@pytest.mark.parametrize(
    "name",
    [
        "",
        "   ",
        "a.b.c.d",
        ".logs",
        "logs.",
        "a..b",
        'logs"; DROP TABLE x; --',
        '"unbalanced',
        'pre"quoted"',
        "logs; DROP TABLE logs",
        "logs) UNION SELECT 1 --",
        "logs app",  # whitespace inside a part
        "lo`gs",
        "lo'gs",
        "(logs)",
        "logs--x",
    ],
)
def test_malformed_table_names_are_refused_before_any_request(name: str) -> None:
    with pytest.raises(ValueError):
        quote_qualified_name(name)


def test_describe_rows_become_columns_with_semantic_types() -> None:
    columns = describe_records_to_columns(
        [
            {
                "Column": "time",
                "Type": "TimestampNanosecond",
                "Key": "PRI",
                "Null": "NO",
                "Default": "",
                "Semantic Type": "TIMESTAMP",
            },
            {
                "Column": "message",
                "Type": "String",
                "Key": "",
                "Null": "YES",
                "Default": "",
                "Semantic Type": "FIELD",
            },
            {"Column": "", "Type": "String"},
        ]
    )
    assert columns == [
        ColumnInfo("time", "TimestampNanosecond", "TIMESTAMP"),
        ColumnInfo("message", "String", "FIELD"),
    ]


def test_resolve_log_columns_prefers_semantic_types_then_conventional_names() -> None:
    columns = [
        ColumnInfo("greptime_timestamp", "TimestampMillisecond", "TIMESTAMP"),
        ColumnInfo("severity_text", "String", "TAG"),
        ColumnInfo("service.name", "String", "TAG"),
        ColumnInfo("content", "String", "FIELD"),
        ColumnInfo("trace_id", "String", "TAG"),
        ColumnInfo("host_name", "String", "TAG"),
    ]
    resolved = resolve_log_columns(columns)
    assert resolved.time == "greptime_timestamp"
    assert resolved.message == "content"
    assert resolved.severity == "severity_text"
    assert resolved.service == "service.name"
    assert resolved.trace_id == "trace_id"
    assert resolved.host == "host_name"
    assert set(resolved.named) == {
        "greptime_timestamp",
        "content",
        "severity_text",
        "service.name",
        "trace_id",
        "host_name",
    }


def test_resolve_log_columns_falls_back_to_the_first_string_field_for_the_message() -> None:
    columns = [
        ColumnInfo("ts", "TimestampSecond", ""),
        ColumnInfo("instance", "String", "TAG"),
        ColumnInfo("line", "String", ""),
        ColumnInfo("value", "Float64", "FIELD"),
    ]
    assert resolve_log_columns(columns).message == "line"


def test_resolve_log_columns_refuses_tables_it_cannot_read_as_logs() -> None:
    with pytest.raises(ValueError, match="no timestamp column"):
        resolve_log_columns([ColumnInfo("message", "String", "FIELD")])
    with pytest.raises(ValueError, match="no message column"):
        resolve_log_columns(
            [
                ColumnInfo("ts", "TimestampSecond", "TIMESTAMP"),
                ColumnInfo("value", "Float64", "FIELD"),
            ]
        )


def test_build_logs_query_applies_every_filter_newest_first() -> None:
    columns = resolve_log_columns(
        [
            ColumnInfo("time", "TimestampNanosecond", "TIMESTAMP"),
            ColumnInfo("message", "String", "FIELD"),
            ColumnInfo("severity", "String", "TAG"),
            ColumnInfo("service_name", "String", "TAG"),
            ColumnInfo("trace_id", "String", "TAG"),
        ]
    )
    statement = build_logs_query(
        "logs",
        columns,
        start=_START,
        service="checkout",
        severity="ERROR",
        keywords=["timeout", "db"],
        trace_id="abc",
        limit=10,
    )
    assert statement == (
        'SELECT * FROM "logs" WHERE "time" >= \'2026-11-29 14:00:00\' '
        "AND lower(\"severity\") IN ('error', 'err', 'fatal', 'critical', 'crit') "
        "AND \"service_name\" = 'checkout' "
        "AND \"trace_id\" = 'abc' "
        "AND (lower(\"message\") LIKE lower('%timeout%') AND lower(\"message\") LIKE lower('%db%')) "
        'ORDER BY "time" DESC LIMIT 10'
    )


@pytest.mark.parametrize(
    ("severity", "expected"),
    [
        ("ERROR", ("error", "err", "fatal", "critical", "crit")),
        ("Warning", ("warn", "warning")),
        ("verbose", ("verbose",)),
    ],
)
def test_severity_values(severity: str, expected: tuple[str, ...]) -> None:
    assert severity_values(severity) == expected


def test_utc_timestamp_normalizes_timezones() -> None:
    assert utc_timestamp(datetime(2026, 11, 29, 16, 0, tzinfo=UTC)) == "2026-11-29 16:00:00"
    assert utc_timestamp(_START) == "2026-11-29 14:00:00"


def test_build_logs_query_with_no_optional_columns_only_filters_by_time() -> None:
    columns = resolve_log_columns(
        [ColumnInfo("ts", "TimestampSecond", "TIMESTAMP"), ColumnInfo("msg", "String", "FIELD")]
    )
    statement = build_logs_query("public.raw", columns, start=_START, keywords=["x"], limit=0)
    assert statement == (
        'SELECT * FROM "public"."raw" WHERE "ts" >= \'2026-11-29 14:00:00\' '
        'AND (lower("msg") LIKE lower(\'%x%\')) ORDER BY "ts" DESC LIMIT 1'
    )


@pytest.mark.parametrize(
    ("column_role", "kwargs"),
    [
        ("service", {"service": "checkout"}),
        ("severity", {"severity": "ERROR"}),
        ("trace_id", {"trace_id": "abc"}),
    ],
)
def test_build_logs_query_refuses_filters_the_table_cannot_express(
    column_role: str, kwargs: dict[str, Any]
) -> None:
    columns = resolve_log_columns(
        [ColumnInfo("ts", "TimestampSecond", "TIMESTAMP"), ColumnInfo("msg", "String", "FIELD")]
    )
    # No statement is built: the search is never silently broadened, and the
    # message names the filter and the way out.
    with pytest.raises(UnsupportedFilter, match=column_role) as caught:
        build_logs_query("public.raw", columns, start=_START, **kwargs)
    assert "query_greptimedb_sql" in str(caught.value)
    assert isinstance(caught.value, ValueError)


def test_build_traces_query_refuses_filters_the_table_cannot_express() -> None:
    columns = resolve_trace_columns(
        [ColumnInfo("ts", "TimestampSecond", "TIMESTAMP"), ColumnInfo("trace_id", "String", "TAG")]
    )
    with pytest.raises(UnsupportedFilter, match="service"):
        build_traces_query("spans", columns, start=_START, service="checkout")
    with pytest.raises(UnsupportedFilter, match="span_name"):
        build_traces_query("spans", columns, start=_START, span_name="GET")


def test_resolve_trace_columns_recognizes_the_native_otlp_status_column() -> None:
    columns = [
        ColumnInfo("start_time", "TimestampNanosecond", "TIMESTAMP"),
        ColumnInfo("trace_id", "String", "TAG"),
        ColumnInfo("span_id", "String", "TAG"),
        ColumnInfo("service_name", "String", "TAG"),
        ColumnInfo("span_name", "String", "TAG"),
        ColumnInfo("duration_nano", "UInt64", "FIELD"),
        ColumnInfo("span_status_code", "String", "TAG"),
    ]
    assert resolve_trace_columns(columns).status == "span_status_code"


def test_otlp_log_table_resolves_service_from_resource_attributes_json() -> None:
    columns = [
        ColumnInfo("timestamp", "TimestampNanosecond", "TIMESTAMP"),
        ColumnInfo("trace_id", "String", "FIELD"),
        ColumnInfo("severity_text", "String", "FIELD"),
        ColumnInfo("body", "String", "FIELD"),
        ColumnInfo("log_attributes", "Json", "FIELD"),
        ColumnInfo("resource_attributes", "Json", "FIELD"),
    ]
    resolved = resolve_log_columns(columns)
    assert (resolved.time, resolved.message, resolved.severity, resolved.trace_id) == (
        "timestamp",
        "body",
        "severity_text",
        "trace_id",
    )
    assert resolved.service is None and resolved.service_json == "resource_attributes"
    statement = build_logs_query(
        "public.opentelemetry_logs",
        resolved,
        start=_START,
        service="cart",
        severity="error",
        limit=10,
    )
    assert "json_get_string(\"resource_attributes\", '$.\"service.name\"') = 'cart'" in statement, (
        statement
    )
    assert "lower(\"severity_text\") IN ('error', 'err', 'fatal', 'critical', 'crit')" in statement
    # A dedicated service column still wins over the JSON fallback.
    with_service = [*columns, ColumnInfo("service_name", "String", "TAG")]
    assert resolve_log_columns(with_service).service == "service_name"
    assert resolve_log_columns(with_service).service_json is None


def test_service_name_from_attributes_accepts_objects_and_json_text() -> None:
    assert service_name_from_attributes({"service.name": "cart", "other": 1}) == "cart"
    assert service_name_from_attributes('{"service.name": "frontend"}') == "frontend"
    assert service_name_from_attributes({"k": "v"}) == ""
    assert service_name_from_attributes("not json") == ""
    assert service_name_from_attributes(None) == ""


def test_time_column_prefers_the_designated_index_over_an_earlier_timestamp_field() -> None:
    # Delayed/backfilled telemetry: ``ingested_at`` (a plain field) precedes the time index.
    columns = [
        ColumnInfo("ingested_at", "TimestampNanosecond", "FIELD"),
        ColumnInfo("event_time", "TimestampNanosecond", "TIMESTAMP"),
        ColumnInfo("trace_id", "String", "TAG"),
        ColumnInfo("body", "String", "FIELD"),
    ]
    assert resolve_time_column(columns) == "event_time"
    assert resolve_log_columns(columns).time == "event_time"
    assert resolve_trace_columns(columns).time == "event_time"
    # Without semantic types (older releases) a timestamp-typed column wins, then a conventional name.
    assert (
        resolve_time_column([ColumnInfo("ts", "TimestampSecond"), ColumnInfo("msg", "String")])
        == "ts"
    )
    assert (
        resolve_time_column([ColumnInfo("time", "String"), ColumnInfo("msg", "String")]) == "time"
    )


def test_builders_bound_both_ends_of_an_absolute_window() -> None:
    columns = resolve_log_columns(
        [ColumnInfo("ts", "TimestampSecond", "TIMESTAMP"), ColumnInfo("msg", "String", "FIELD")]
    )
    start = datetime(2026, 12, 7, 14, 5, tzinfo=UTC)
    end = datetime(2026, 12, 7, 14, 20, tzinfo=UTC)
    statement = build_logs_query("public.raw", columns, start=start, end=end, limit=5)
    assert "WHERE \"ts\" >= '2026-12-07 14:05:00' AND \"ts\" < '2026-12-07 14:20:00'" in statement
    # A relative window keeps the lower bound only.
    assert "< '" not in build_logs_query("public.raw", columns, start=start, limit=5)
    traces = resolve_trace_columns(
        [ColumnInfo("ts", "TimestampSecond", "TIMESTAMP"), ColumnInfo("trace_id", "String", "TAG")]
    )
    assert "AND \"ts\" < '2026-12-07 14:20:00'" in build_traces_query(
        "spans", traces, start=start, end=end
    )


def test_resolve_time_window_accepts_iso_and_epoch_and_rejects_inconsistent_requests() -> None:
    now = datetime(2026, 12, 8, 15, 0, tzinfo=UTC)
    relative = resolve_time_window(30, None, None, now=now)
    assert isinstance(relative, TimeWindow) and relative.seconds == 1800 and relative.end == now
    absolute = resolve_time_window(30, "2026-12-07T14:05:00Z", "2026-12-07T14:20:00Z", now=now)
    assert isinstance(absolute, TimeWindow) and absolute.minutes == 15
    epoch = int(datetime(2026, 12, 8, 14, 0, tzinfo=UTC).timestamp())
    assert isinstance(resolve_time_window(30, str(epoch), None, now=now), TimeWindow)
    assert (
        resolve_time_window(30, None, "2026-12-07T14:20:00Z", now=now)
        == "`start` is required when `end` is given."
    )
    assert "before `end`" in str(
        resolve_time_window(30, "2026-12-07T14:20:00Z", "2026-12-07T14:05:00Z", now=now)
    )
    assert "Could not parse" in str(resolve_time_window(30, "yesterday-ish", None, now=now))
