"""Response normalization for both GreptimeDB wire formats (0.x and 1.x)."""

from __future__ import annotations

from typing import Any

import pytest

from integrations.greptimedb.normalization import (
    column_schemas_from_sql_payload,
    epoch_seconds,
    error_message,
    iso_from_epoch_seconds,
    parse_promql_payload,
    records_from_sql_payload,
    rows_as_records,
    series_from_columns,
)

# Recorded from GreptimeDB 1.3.1: ``output[0].records`` is an object.
SQL_V1: dict[str, Any] = {
    "output": [
        {
            "records": {
                "schema": {
                    "column_schemas": [
                        {"name": "greptime_timestamp", "data_type": "TimestampMillisecond"},
                        {"name": "greptime_value", "data_type": "Float64"},
                        {"name": "instance", "data_type": "String"},
                    ]
                },
                "rows": [
                    [1795962459077, 24000.0, "127.0.0.1:4400"],
                    [1795962429077, 24000.0, "127.0.0.1:4400"],
                ],
                "total_rows": 2,
            }
        }
    ],
    "execution_time_ms": 18,
}

# GreptimeDB 0.x: ``output[0].records`` is a list beside ``output[0].schema``.
SQL_V0: dict[str, Any] = {
    "output": [
        {
            "records": [[1795962459077, 24000.0, "127.0.0.1:4400"]],
            "schema": {
                "column_schemas": [
                    {"name": "greptime_timestamp", "data_type": "TimestampMillisecond"},
                    {"name": "greptime_value", "data_type": "Float64"},
                    {"name": "instance", "data_type": "String"},
                ]
            },
        }
    ]
}

# Recorded from 1.3.1 ``GET /v1/promql?query=count(...)+by+(app)&start&end&step``.
PROMQL_V1: dict[str, Any] = {
    "output": [
        {
            "records": {
                "schema": {
                    "column_schemas": [
                        {"name": "app", "data_type": "String"},
                        {"name": "greptime_timestamp", "data_type": "TimestampMillisecond"},
                        {
                            "name": "count(greptime_cpu_limit_in_millicores.greptime_value)",
                            "data_type": "Int64",
                        },
                    ]
                },
                "rows": [
                    ["greptime-standalone", 1795962201000, 1],
                    ["greptime-standalone", 1795962261000, 1],
                    ["greptime-standalone", 1795962321000, 1],
                ],
                "total_rows": 3,
            }
        }
    ],
    "execution_time_ms": 9,
}

PROMQL_V0_MATRIX: dict[str, Any] = {
    "status": "success",
    "data": {
        "resultType": "matrix",
        "result": [
            {
                "metric": {"__name__": "http_requests_total", "service": "checkout"},
                "values": [[1700000000, "1"], [1700000015, "2"]],
            },
            {
                "metric": {"__name__": "http_requests_total", "service": "payments"},
                "values": [[1700000000, "7"]],
            },
        ],
    },
}


@pytest.mark.parametrize("payload", [SQL_V1, SQL_V0], ids=["v1", "v0"])
def test_both_sql_shapes_yield_the_same_columns_and_rows(payload: dict[str, Any]) -> None:
    columns = column_schemas_from_sql_payload(payload)
    assert [c["name"] for c in columns] == ["greptime_timestamp", "greptime_value", "instance"]
    assert columns[0]["data_type"] == "TimestampMillisecond"
    names, rows = records_from_sql_payload(payload)
    assert names == ["greptime_timestamp", "greptime_value", "instance"]
    assert rows[0] == [1795962459077, 24000.0, "127.0.0.1:4400"]
    records = rows_as_records(columns, rows)
    assert records[0]["greptime_value"] == 24000.0
    assert rows_as_records(names, rows)[0] == records[0]


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"output": []},
        {"output": [{"records": []}]},
        {"output": [{"records": {"rows": "x"}}]},
        "junk",
    ],
)
def test_empty_or_malformed_payloads_have_no_rows(payload: Any) -> None:
    assert records_from_sql_payload(payload) == ([], [])


def test_epoch_seconds_follows_the_column_resolution() -> None:
    assert epoch_seconds(1795962459077, "TimestampMillisecond") == 1795962459.077
    assert epoch_seconds(1795962459077000000, "TimestampNanosecond") == 1795962459.077
    assert epoch_seconds(1795962459, "TimestampSecond") == 1795962459
    assert epoch_seconds("2025-01-01", "String") == "2025-01-01"
    assert epoch_seconds(True, "TimestampSecond") is True
    assert iso_from_epoch_seconds(1795962459.077) == "2026-11-29T14:27:39.077000+00:00"
    assert iso_from_epoch_seconds("x") == "x"


def test_error_message_prefers_the_json_error_field() -> None:
    body = '{"code":4001,"error":"Failed to plan SQL: Table not found: greptime.public.missing_table","execution_time_ms":0}'
    assert (
        error_message(body) == "Failed to plan SQL: Table not found: greptime.public.missing_table"
    )
    assert (
        error_message('{"status":"error","errorType":"invalid","error":"parse error"}')
        == "parse error"
    )
    assert error_message("plain text\nsecond line") == "plain text second line"
    assert error_message("") == ""
    assert error_message("x" * 500) == "x" * 200


def test_promql_v1_columnar_result_is_grouped_into_series() -> None:
    parsed = parse_promql_payload(PROMQL_V1)
    assert parsed["success"] is True and parsed["result_type"] == "matrix"
    assert parsed["series_count"] == 1
    series = parsed["series"][0]
    assert series["metric"] == {
        "app": "greptime-standalone",
        "__name__": "count(greptime_cpu_limit_in_millicores.greptime_value)",
    }
    assert series["values"] == [
        [1795962201.0, 1],
        [1795962261.0, 1],
        [1795962321.0, 1],
    ]


def test_promql_v0_prometheus_result_is_passed_through() -> None:
    parsed = parse_promql_payload(PROMQL_V0_MATRIX)
    assert parsed["success"] is True and parsed["series_count"] == 2
    assert parsed["series"][1]["metric"]["service"] == "payments"
    assert parsed["series"][0]["values"] == [[1700000000, "1"], [1700000015, "2"]]


def test_promql_v0_instant_vector_and_errors() -> None:
    parsed = parse_promql_payload(
        {
            "status": "success",
            "data": {"resultType": "vector", "result": [{"metric": {"a": "b"}, "value": [1, "2"]}]},
        }
    )
    assert parsed["series"] == [{"metric": {"a": "b"}, "values": [[1, "2"]]}]
    failed = parse_promql_payload({"status": "error", "errorType": "invalid", "error": "bad"})
    assert failed == {"success": False, "error": "bad", "error_type": "invalid"}
    assert parse_promql_payload([])["success"] is False


def test_series_from_columns_splits_tags_and_multiple_value_columns() -> None:
    columns = [
        {"name": "ts", "data_type": "TimestampSecond"},
        {"name": "host", "data_type": "String"},
        {"name": "cpu", "data_type": "Float64"},
        {"name": "mem", "data_type": "Float64"},
    ]
    rows = [[10, "a", 0.5, 100], [11, "a", 0.6, 110], [10, "b", 0.1, 10]]
    series = series_from_columns(columns, rows)
    keys = sorted((s["metric"]["host"], s["metric"]["__name__"]) for s in series)
    assert keys == [("a", "cpu"), ("a", "mem"), ("b", "cpu"), ("b", "mem")]
    cpu_a = next(s for s in series if s["metric"] == {"host": "a", "__name__": "cpu"})
    assert cpu_a["values"] == [[10.0, 0.5], [11.0, 0.6]]
    assert series_from_columns([{"name": "x", "data_type": "String"}], [["a"]]) == []
