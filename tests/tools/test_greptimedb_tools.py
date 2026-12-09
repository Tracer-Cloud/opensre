"""GreptimeDB tools: registry reachability, SQL construction, normalization, and evidence."""

from __future__ import annotations

import base64
import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest

from core.domain.types.evidence import CATALOG_ENTRIES_KEY
from core.domain.types.tools import ToolSurface
from core.tool import SideEffectLevel
from core.tool.execution import availability_view
from integrations.greptimedb import classify
from integrations.greptimedb.client import GreptimeDBClient
from integrations.greptimedb.config import GreptimeDBConfig
from integrations.greptimedb.sql_builder import ColumnInfo, resolve_trace_columns
from integrations.greptimedb.tools.list_greptimedb_tables_tool import (
    list_greptimedb_tables,
)
from integrations.greptimedb.tools.list_greptimedb_tables_tool.tool import (
    _map_list_greptimedb_tables,
)
from integrations.greptimedb.tools.query_greptimedb_logs_tool import query_greptimedb_logs
from integrations.greptimedb.tools.query_greptimedb_logs_tool.tool import (
    _map_query_greptimedb_logs,
)
from integrations.greptimedb.tools.query_greptimedb_metrics_tool import query_greptimedb_metrics
from integrations.greptimedb.tools.query_greptimedb_metrics_tool.tool import (
    _map_query_greptimedb_metrics,
)
from integrations.greptimedb.tools.query_greptimedb_sql_tool import query_greptimedb_sql
from integrations.greptimedb.tools.query_greptimedb_sql_tool.tool import (
    _map_query_greptimedb_sql,
)
from integrations.greptimedb.tools.query_greptimedb_traces_tool import (
    query_greptimedb_traces,
)
from integrations.greptimedb.tools.query_greptimedb_traces_tool.tool import (
    _map_query_greptimedb_traces,
    group_spans_into_traces,
)
from tests.tools.conftest import BaseToolContract
from tools.registry import get_registered_tool, integration_of_tool

_CREDS: dict[str, Any] = {
    "endpoint": "http://greptimedb.test:4000",
    "database": "public",
    "username": "greptime",
    "password": "pw",
}
_ALL_TOOLS = (
    "query_greptimedb_logs",
    "query_greptimedb_metrics",
    "query_greptimedb_traces",
    "list_greptimedb_tables",
    "query_greptimedb_sql",
)
_CONFIG: dict[str, Any] = {
    **_CREDS,
    "logs_table": "logs",
    "traces_table": "opentelemetry_trace",
    "timeout_seconds": 10.0,
    "max_results": 100,
}

# Recorded ``DESCRIBE`` shape (Column | Type | Key | Null | Default | Semantic Type).
_DESCRIBE_LOGS = {
    "output": [
        {
            "records": {
                "schema": {
                    "column_schemas": [
                        {"name": "Column", "data_type": "String"},
                        {"name": "Type", "data_type": "String"},
                        {"name": "Key", "data_type": "String"},
                        {"name": "Null", "data_type": "String"},
                        {"name": "Default", "data_type": "String"},
                        {"name": "Semantic Type", "data_type": "String"},
                    ]
                },
                "rows": [
                    ["time", "TimestampNanosecond", "PRI", "NO", "", "TIMESTAMP"],
                    ["message", "String", "", "YES", "", "FIELD"],
                    ["severity", "String", "PRI", "YES", "", "TAG"],
                    ["service_name", "String", "PRI", "YES", "", "TAG"],
                    ["trace_id", "String", "PRI", "YES", "", "TAG"],
                    ["host", "String", "PRI", "YES", "", "TAG"],
                    ["http.status_code", "Int32", "", "YES", "", "FIELD"],
                ],
                "total_rows": 7,
            }
        }
    ]
}

_LOG_ROWS = {
    "output": [
        {
            "records": {
                "schema": {
                    "column_schemas": [
                        {"name": "time", "data_type": "TimestampNanosecond"},
                        {"name": "message", "data_type": "String"},
                        {"name": "severity", "data_type": "String"},
                        {"name": "service_name", "data_type": "String"},
                        {"name": "trace_id", "data_type": "String"},
                        {"name": "host", "data_type": "String"},
                        {"name": "http.status_code", "data_type": "Int32"},
                    ]
                },
                "rows": [
                    [
                        1795962501000000000,
                        "connection refused to db",
                        "ERROR",
                        "checkout",
                        "abc123",
                        "pod-2",
                        500,
                    ],
                    [
                        1795962441000000000,
                        "request completed",
                        "INFO",
                        "checkout",
                        "def456",
                        "pod-2",
                        200,
                    ],
                    [
                        1795962381000000000,
                        "upstream timeout; it's slow",
                        "WARN",
                        "checkout",
                        "",
                        "pod-1",
                        504,
                    ],
                ],
                "total_rows": 3,
            }
        }
    ]
}

_PROMQL_RANGE = {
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
                    ["greptime-standalone", 1795962261000, 2],
                ],
                "total_rows": 2,
            }
        }
    ]
}


@pytest.fixture
def fake_greptimedb(monkeypatch: pytest.MonkeyPatch) -> list[httpx.Request]:
    """Serve recorded responses for DESCRIBE / SELECT / PromQL and capture what was sent."""
    sent: list[httpx.Request] = []

    def _handle(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        if request.url.path == "/v1/promql/range":
            return httpx.Response(HTTPStatus.NOT_FOUND)
        if request.url.path == "/v1/promql":
            return httpx.Response(HTTPStatus.OK, json=_PROMQL_RANGE)
        sql = parse_qs(request.content.decode())["sql"][0]
        if sql.startswith("DESCRIBE"):
            return httpx.Response(HTTPStatus.OK, json=_DESCRIBE_LOGS)
        if sql.startswith("SELECT"):
            return httpx.Response(HTTPStatus.OK, json=_LOG_ROWS)
        return httpx.Response(
            HTTPStatus.BAD_REQUEST,
            json={"code": 4001, "error": "Failed to plan SQL: Table not found: x"},
        )

    transport = httpx.MockTransport(_handle)

    def _get_client(self: GreptimeDBClient) -> httpx.Client:
        if self._client is None:
            self._client = httpx.Client(base_url=self.config.endpoint, transport=transport)
        return self._client

    monkeypatch.setattr(GreptimeDBClient, "_get_client", _get_client)
    return sent


def _registered(name: str) -> Any:
    registered = get_registered_tool(name)
    assert registered is not None, f"{name} is not registered"
    return registered


class TestLogsContract(BaseToolContract):
    def get_tool_under_test(self) -> Any:
        return _registered("query_greptimedb_logs")


class TestMetricsContract(BaseToolContract):
    def get_tool_under_test(self) -> Any:
        return _registered("query_greptimedb_metrics")


def test_tools_are_registered_read_only_and_owned_by_greptimedb() -> None:
    for name in _ALL_TOOLS:
        registered = _registered(name)
        assert integration_of_tool(name) == "greptimedb"
        assert registered.side_effect_level is SideEffectLevel.READ_ONLY
        assert registered.concurrency_safe is True
        assert ToolSurface.CHAT in registered.surfaces
        public_names = set(registered.public_input_schema.get("properties", {}))
        for secret in (
            "endpoint",
            "database",
            "username",
            "password",
            "token",
            "timeout_seconds",
            "max_results",
        ):
            assert secret not in public_names, (name, secret)


def test_every_greptimedb_tool_is_reachable_from_a_minimal_classified_config() -> None:
    """The gate that left other vendors' tools dead: classified creds ⇒ tool available."""
    cfg, key = classify(_CREDS, "rec")
    assert key == "greptimedb"
    view = availability_view({key: cfg})
    for name in _ALL_TOOLS:
        assert _registered(name).is_available(view) is True, name
    assert _registered("query_greptimedb_logs").is_available({}) is False
    assert (
        _registered("query_greptimedb_metrics").is_available({"greptimedb": {"endpoint": "x"}})
        is False
    )


def test_logs_tool_builds_a_quoted_time_bounded_query_and_normalizes_rows(
    fake_greptimedb: list[httpx.Request],
) -> None:
    result = query_greptimedb_logs(
        table="logs",
        service="checkout",
        severity="error",
        keywords="timeout, refused",
        time_range_minutes=30,
        limit=25,
        **_CONFIG,
    )
    assert result["available"] is True, result
    assert result["total"] == 3 and result["effective_limit"] == 25
    assert result["truncated"] is False
    assert result["logs"][0]["timestamp"] == "2026-11-29T14:28:21+00:00"
    assert result["logs"][0]["severity"] == "ERROR"
    assert result["logs"][0]["attributes"] == {"http.status_code": 500}
    assert [log["message"] for log in result["error_logs"]] == [
        "connection refused to db",
        "upstream timeout; it's slow",
    ]
    assert result["columns"]["time"] == "time" and result["columns"]["service"] == "service_name"

    describe, select = (parse_qs(r.content.decode())["sql"][0] for r in fake_greptimedb)
    assert describe == 'DESCRIBE "logs"'
    assert select.startswith('SELECT * FROM "logs" WHERE "time" >= \'202')
    for fragment in (
        "lower(\"severity\") IN ('error', 'err', 'fatal', 'critical', 'crit')",
        "\"service_name\" = 'checkout'",
        "(lower(\"message\") LIKE lower('%timeout%') AND lower(\"message\") LIKE lower('%refused%'))",
        'ORDER BY "time" DESC LIMIT 26',  # limit + one lookahead row
    ):
        assert fragment in select, select
    assert "trace_id" not in select


def test_logs_tool_quotes_schema_qualified_tables_and_trace_ids(
    fake_greptimedb: list[httpx.Request],
) -> None:
    result = query_greptimedb_logs(table="logs.app_logs", trace_id="o'brien", **_CONFIG)
    assert result["available"] is True, result
    describe, select = (parse_qs(r.content.decode())["sql"][0] for r in fake_greptimedb)
    assert describe == 'DESCRIBE "logs"."app_logs"'
    assert select.startswith('SELECT * FROM "logs"."app_logs" WHERE "time" >= \'')
    assert "\"trace_id\" = 'o''brien'" in select


def test_logs_tool_reports_a_missing_table_with_the_servers_message(
    fake_greptimedb: list[httpx.Request], monkeypatch: pytest.MonkeyPatch
) -> None:
    def _missing(self: GreptimeDBClient) -> httpx.Client:
        def _handle(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                HTTPStatus.BAD_REQUEST,
                json={
                    "code": 4001,
                    "error": "Failed to plan SQL: Table not found: greptime.public.nope",
                    "execution_time_ms": 0,
                },
            )

        return httpx.Client(base_url=self.config.endpoint, transport=httpx.MockTransport(_handle))

    monkeypatch.setattr(GreptimeDBClient, "_get_client", _missing)
    result = query_greptimedb_logs(table="nope", **_CONFIG)
    assert result["available"] is False
    assert "Table not found: greptime.public.nope" in result["error"]
    assert result["table"] == "nope"


def test_logs_tool_rejects_a_table_without_a_message_or_time_column(
    fake_greptimedb: list[httpx.Request], monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [
        ["greptime_timestamp", "TimestampMillisecond", "PRI", "NO", "", "TIMESTAMP"],
        ["greptime_value", "Float64", "", "YES", "", "FIELD"],
        ["instance", "String", "PRI", "YES", "", "TAG"],
    ]
    payload = {
        "output": [
            {
                "records": {
                    "schema": _DESCRIBE_LOGS["output"][0]["records"]["schema"],
                    "rows": rows,
                    "total_rows": 3,
                }
            }
        ]
    }

    def _metric_table(self: GreptimeDBClient) -> httpx.Client:
        return httpx.Client(
            base_url=self.config.endpoint,
            transport=httpx.MockTransport(lambda _r: httpx.Response(HTTPStatus.OK, json=payload)),
        )

    monkeypatch.setattr(GreptimeDBClient, "_get_client", _metric_table)
    result = query_greptimedb_logs(table="public.some_metric", **_CONFIG)
    assert result["available"] is False
    assert "does not look like a log table" in result["error"]
    assert "message column" in result["error"]


def test_logs_tool_is_unavailable_without_config_or_with_a_half_credential_pair(
    fake_greptimedb: list[httpx.Request],
) -> None:
    assert "not configured" in query_greptimedb_logs(query="x")["error"]
    no_database: dict[str, Any] = {**_CREDS, "database": ""}
    half_pair: dict[str, Any] = {**_CREDS, "password": ""}
    assert "not configured" in query_greptimedb_logs(**no_database)["error"]
    half = query_greptimedb_logs(**half_pair)
    assert "both username and password" in half["error"]
    assert fake_greptimedb == []


def test_logs_evidence_mapper_cites_counts_and_truncation() -> None:
    logs = [{"message": "a", "severity": "ERROR"}, {"message": "b", "severity": "INFO"}]
    evidence: dict[str, Any] = {}
    _map_query_greptimedb_logs(
        evidence,
        {
            "available": True,
            "logs": logs,
            "error_logs": logs[:1],
            "total": 50,
            "effective_limit": 50,
            "service": "checkout",
        },
        {"limit": 50},
    )
    assert "50 log(s), 1 error(s) for checkout" in evidence[CATALOG_ENTRIES_KEY][-1]["summary"]
    capped = {
        "available": True,
        "logs": logs,
        "error_logs": logs[:1],
        "total": 51,
        "truncated": True,
        "effective_limit": 50,
        "service": "checkout",
    }
    evidence = {}
    _map_query_greptimedb_logs(evidence, capped, {"limit": 50})
    assert "51+ log(s), 1 error(s) for checkout" in evidence[CATALOG_ENTRIES_KEY][-1]["summary"]
    assert evidence["greptimedb_logs"] == logs
    empty: dict[str, Any] = {}
    _map_query_greptimedb_logs(empty, {"available": True, "logs": []}, {})
    _map_query_greptimedb_logs(empty, {"available": False, "logs": logs}, {})
    assert CATALOG_ENTRIES_KEY not in empty


def test_metrics_tool_normalizes_series_and_summarizes_them(
    fake_greptimedb: list[httpx.Request],
) -> None:
    result = query_greptimedb_metrics(
        "count(greptime_cpu_limit_in_millicores) by (app)",
        time_range_minutes=30,
        step_seconds=60,
        **_CONFIG,
    )
    assert result["available"] is True, result
    assert result["series_count"] == 1 and result["point_count"] == 2
    assert (
        result["series"][0]["metric"]["__name__"]
        == "count(greptime_cpu_limit_in_millicores.greptime_value)"
    )
    assert result["summary"] == [
        {
            "labels": {"app": "greptime-standalone"},
            "points": 2,
            "name": "count(greptime_cpu_limit_in_millicores.greptime_value)",
            "last": 2.0,
            "min": 1.0,
            "max": 2.0,
        }
    ]
    assert "truncation_note" not in result
    request = fake_greptimedb[-1]
    assert request.url.path == "/v1/promql"
    assert request.url.params["query"] == "count(greptime_cpu_limit_in_millicores) by (app)"
    assert request.url.params["step"] == "60s"
    assert abs(float(request.url.params["end"]) - float(request.url.params["start"]) - 30 * 60) < 1


def test_metrics_tool_truncates_points_and_series_and_reports_it() -> None:
    class _Backend:
        def query_metrics(self, **_kwargs: Any) -> dict[str, Any]:
            return {
                "success": True,
                "result_type": "matrix",
                "series": [
                    {
                        "metric": {"__name__": "a", "i": str(i)},
                        "values": [[n, n] for n in range(10)],
                    }
                    for i in range(3)
                ],
            }

    result = query_greptimedb_metrics(
        "a",
        limit=4,
        max_results=2,
        greptimedb_backend=_Backend(),
        **{k: v for k, v in _CONFIG.items() if k != "max_results"},
    )
    assert result["series_count"] == 2 and "truncation_note" in result
    assert "series truncated to 2 of 3" in result["truncation_note"]
    assert "most recent 4" in result["truncation_note"]
    assert result["series"][0]["values"] == [[6, 6], [7, 7], [8, 8], [9, 9]]
    assert result["summary"][0]["last"] == 9.0 and result["summary"][0]["name"] == "a"
    assert result["series"][0]["metric"]["__name__"] == "a"


def test_metrics_tool_surfaces_query_errors_and_empty_results() -> None:
    class _Failing:
        def query_metrics(self, **_kwargs: Any) -> dict[str, Any]:
            return {"success": False, "error": "unexpected end of input inside braces"}

    failed = query_greptimedb_metrics("{", greptimedb_backend=_Failing(), **_CONFIG)
    assert failed["available"] is False and "unexpected end of input" in failed["error"]
    assert "A PromQL" in query_greptimedb_metrics("  ", **_CONFIG)["error"]

    class _Empty:
        def query_metrics(self, **_kwargs: Any) -> dict[str, Any]:
            return {"success": True, "series": []}

    empty = query_greptimedb_metrics("up", greptimedb_backend=_Empty(), **_CONFIG)
    assert empty["available"] is True and empty["series_count"] == 0
    assert "matched no series" in empty["message"]
    assert "not configured" in query_greptimedb_metrics("up")["error"]


def test_metrics_evidence_mapper_cites_the_series_count_and_query() -> None:
    evidence: dict[str, Any] = {}
    output = {
        "available": True,
        "series_count": 2,
        "query": "up",
        "series": [{"metric": {}, "values": [[1, "1"]]}],
    }
    _map_query_greptimedb_metrics(evidence, output, {})
    assert "2 series for up" in evidence[CATALOG_ENTRIES_KEY][-1]["summary"]
    assert evidence["greptimedb_metric_results"] is output
    untouched: dict[str, Any] = {}
    _map_query_greptimedb_metrics(untouched, {"available": True, "series_count": 0}, {})
    _map_query_greptimedb_metrics(untouched, {"available": False, "series_count": 1}, {})
    assert CATALOG_ENTRIES_KEY not in untouched


# ---------------------------------------------------------------------------
# Traces
# ---------------------------------------------------------------------------

_DESCRIBE_TRACES = {
    "output": [
        {
            "records": {
                "schema": _DESCRIBE_LOGS["output"][0]["records"]["schema"],
                "rows": [
                    ["start_time", "TimestampNanosecond", "PRI", "NO", "", "TIMESTAMP"],
                    ["trace_id", "String", "PRI", "YES", "", "TAG"],
                    ["span_id", "String", "", "NO", "", "TAG"],
                    ["parent_span_id", "String", "", "YES", "", "TAG"],
                    ["service_name", "String", "PRI", "YES", "", "TAG"],
                    ["span_name", "String", "", "YES", "", "TAG"],
                    ["duration_nano", "UInt64", "", "YES", "", "FIELD"],
                    ["status_code", "String", "", "YES", "", "TAG"],
                ],
                "total_rows": 8,
            }
        }
    ]
}

# Two traces: one healthy (root + child), one with an ERROR child span.
_SPAN_ROWS = [
    [1795962505000000000, "t1", "s1", "", "gateway", "GET /checkout", 2_500_000_000, "OK"],
    [1795962506000000000, "t1", "s2", "s1", "orders", "PlaceOrder", 900_000_000, "OK"],
    [1795962440000000000, "t2", "s3", "", "gateway", "GET /cart", 3_000_000_000, "OK"],
    [1795962441000000000, "t2", "s4", "s3", "cart", "LoadCart", 1_200_000_000, "ERROR"],
]


@pytest.fixture
def fake_traces_db(monkeypatch: pytest.MonkeyPatch) -> list[httpx.Request]:
    sent: list[httpx.Request] = []
    span_schema = {
        "column_schemas": [
            {"name": "start_time", "data_type": "TimestampNanosecond"},
            {"name": "trace_id", "data_type": "String"},
            {"name": "span_id", "data_type": "String"},
            {"name": "parent_span_id", "data_type": "String"},
            {"name": "service_name", "data_type": "String"},
            {"name": "span_name", "data_type": "String"},
            {"name": "duration_nano", "data_type": "UInt64"},
            {"name": "status_code", "data_type": "String"},
        ]
    }

    def _handle(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        sql = parse_qs(request.content.decode())["sql"][0]
        if sql.startswith("DESCRIBE"):
            if "missing" in sql:
                return httpx.Response(
                    HTTPStatus.BAD_REQUEST,
                    json={"code": 4001, "error": "Failed to plan SQL: Table not found: missing"},
                )
            if "metric" in sql:
                return httpx.Response(
                    HTTPStatus.OK,
                    json={
                        "output": [
                            {
                                "records": {
                                    "schema": _DESCRIBE_LOGS["output"][0]["records"]["schema"],
                                    "rows": [
                                        [
                                            "greptime_timestamp",
                                            "TimestampMillisecond",
                                            "PRI",
                                            "NO",
                                            "",
                                            "TIMESTAMP",
                                        ]
                                    ],
                                    "total_rows": 1,
                                }
                            }
                        ]
                    },
                )
            return httpx.Response(HTTPStatus.OK, json=_DESCRIBE_TRACES)
        if sql.startswith("SELECT"):
            return httpx.Response(
                HTTPStatus.OK,
                json={
                    "output": [
                        {"records": {"schema": span_schema, "rows": _SPAN_ROWS, "total_rows": 4}}
                    ]
                },
            )
        return httpx.Response(HTTPStatus.BAD_REQUEST, json={"code": 1001, "error": "unexpected"})

    monkeypatch.setattr(
        GreptimeDBClient,
        "_get_client",
        lambda self: httpx.Client(
            base_url=self.config.endpoint, transport=httpx.MockTransport(_handle)
        ),
    )
    return sent


class TestTracesContract(BaseToolContract):
    def get_tool_under_test(self) -> Any:
        return _registered("query_greptimedb_traces")


class TestTablesContract(BaseToolContract):
    def get_tool_under_test(self) -> Any:
        return _registered("list_greptimedb_tables")


class TestSqlContract(BaseToolContract):
    def get_tool_under_test(self) -> Any:
        return _registered("query_greptimedb_sql")


def test_traces_tool_groups_spans_by_trace_with_root_span_and_errors(
    fake_traces_db: list[httpx.Request],
) -> None:
    result = query_greptimedb_traces(
        service="gateway",
        time_range_minutes=15,
        limit=10,
        **{**_CONFIG, "table": "opentelemetry_trace"},
    )
    assert result["available"] is True, result
    assert result["trace_count"] == 2 and result["span_count"] == 4 and result["total_spans"] == 4
    first, second = result["traces"]
    # Newest trace first: t1 (gateway → orders) is healthy, t2 (older) carries an ERROR child.
    assert (
        first["trace_id"] == "t1"
        and first["error"] is False
        and first["root_span"] == "GET /checkout"
        and first["service"] == "gateway"
    )
    assert first["duration_ms"] == 2500.0 and first["span_count"] == 2
    assert [span["name"] for span in first["spans"]] == ["GET /checkout", "PlaceOrder"]
    assert first["start"] == "2026-11-29T14:28:25+00:00"
    assert "truncation_note" not in result
    assert (
        second["trace_id"] == "t2"
        and second["error"] is True
        and second["root_span"] == "GET /cart"
    )
    assert second["duration_ms"] == 3000.0
    assert (
        second["spans"][1]["parent_span_id"] == "s3" and second["spans"][1]["duration_ms"] == 1200.0
    )
    assert "truncation_note" not in result

    describe, select = (parse_qs(r.content.decode())["sql"][0] for r in fake_traces_db)
    assert describe == 'DESCRIBE "opentelemetry_trace"'
    assert select.startswith('SELECT * FROM "opentelemetry_trace" WHERE "start_time" >= \'202')
    assert "\"service_name\" = 'gateway'" in select
    assert 'ORDER BY "start_time" DESC LIMIT 10' in select

    # A row count at the cap means some traces may be incomplete.
    capped = query_greptimedb_traces(limit=2, **{**_CONFIG, "table": "opentelemetry_trace"})
    assert "span rows hit the limit of 2" in capped["truncation_note"]
    assert (
        'ORDER BY "start_time" DESC LIMIT 2'
        in parse_qs(fake_traces_db[-1].content.decode())["sql"][0]
    )


def test_traces_tool_filters_by_trace_id_and_span_name(fake_traces_db: list[httpx.Request]) -> None:
    query_greptimedb_traces(trace_id="t1", span_name="order", **_CONFIG)
    select = parse_qs(fake_traces_db[-1].content.decode())["sql"][0]
    assert "\"trace_id\" = 't1'" in select
    assert "lower(\"span_name\") LIKE lower('%order%')" in select


def test_traces_tool_explains_missing_or_non_span_tables(
    fake_traces_db: list[httpx.Request],
) -> None:
    missing = query_greptimedb_traces(table="missing", **_CONFIG)
    assert missing["available"] is False and "Table not found: missing" in missing["error"]
    metric = query_greptimedb_traces(table="public.metric", **_CONFIG)
    assert metric["available"] is False and "does not look like a spans table" in metric["error"]
    assert "trace_id" in metric["error"]


def test_traces_evidence_mapper_cites_trace_and_error_counts() -> None:
    traces = [{"trace_id": "t", "error": True, "span_count": 2}]
    evidence: dict[str, Any] = {}
    _map_query_greptimedb_traces(
        evidence,
        {"available": True, "traces": traces, "span_count": 2, "table": "x"},
        {"service": "gateway"},
    )
    assert (
        evidence[CATALOG_ENTRIES_KEY][-1]["summary"]
        == "1 trace(s), 2 span(s), 1 with errors for gateway"
    )
    assert evidence["greptimedb_traces"] == traces
    untouched: dict[str, Any] = {}
    _map_query_greptimedb_traces(untouched, {"available": True, "traces": []}, {})
    assert CATALOG_ENTRIES_KEY not in untouched


def test_group_spans_into_traces_sorts_and_caps() -> None:
    columns = resolve_trace_columns(
        [
            ColumnInfo("t", "TimestampSecond", "TIMESTAMP"),
            ColumnInfo("trace_id", "String", "TAG"),
            ColumnInfo("span_id", "String"),
            ColumnInfo("parent_span_id", "String"),
            ColumnInfo("duration_ms", "Int64"),
        ]
    )
    # Two roots (no parent) in different traces; the newest trace is kept under the cap.
    records = [
        {"t": 5, "trace_id": "b", "span_id": "x", "parent_span_id": "", "duration_ms": 10},
        {"t": 1, "trace_id": "a", "span_id": "y", "parent_span_id": "", "duration_ms": 20},
        {"t": 2, "trace_id": "a", "span_id": "z", "parent_span_id": "y", "duration_ms": 30},
    ]
    traces = group_spans_into_traces(records, columns, {"t": "TimestampSecond"}, limit=1)
    assert [t["trace_id"] for t in traces] == ["b"]
    assert traces[0]["root_observed"] is True
    assert traces[0]["duration_ms"] == 10.0 and traces[0]["span_count"] == 1


# ---------------------------------------------------------------------------
# Tables
# ---------------------------------------------------------------------------

_TABLES_ROWS = [
    ["public", "gen_ai_client_token_usage_bucket", "BASE TABLE"],
    ["public", "greptime_app_version", "BASE TABLE"],
    ["logs", "logs", "BASE TABLE"],
]
_TABLES_SCHEMA = {
    "column_schemas": [
        {"name": "table_schema", "data_type": "String"},
        {"name": "table_name", "data_type": "String"},
        {"name": "table_type", "data_type": "String"},
    ]
}


@pytest.fixture
def fake_tables_db(monkeypatch: pytest.MonkeyPatch) -> list[httpx.Request]:
    sent: list[httpx.Request] = []

    def _handle(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        sql = parse_qs(request.content.decode())["sql"][0]
        if sql == "SHOW DATABASES":
            return httpx.Response(
                HTTPStatus.OK,
                json={
                    "output": [
                        {
                            "records": {
                                "schema": {
                                    "column_schemas": [{"name": "Database", "data_type": "String"}]
                                },
                                "rows": [
                                    ["greptime_private"],
                                    ["information_schema"],
                                    ["public"],
                                    ["logs"],
                                ],
                                "total_rows": 4,
                            }
                        }
                    ]
                },
            )
        if sql.startswith("SELECT table_schema"):
            return httpx.Response(
                HTTPStatus.OK,
                json={
                    "output": [
                        {
                            "records": {
                                "schema": _TABLES_SCHEMA,
                                "rows": _TABLES_ROWS,
                                "total_rows": 3,
                            }
                        }
                    ]
                },
            )
        if sql.startswith("DESCRIBE"):
            return httpx.Response(HTTPStatus.OK, json=_DESCRIBE_LOGS)
        return httpx.Response(
            HTTPStatus.BAD_REQUEST,
            json={"code": 4001, "error": "Failed to plan SQL: Table not found: x"},
        )

    monkeypatch.setattr(
        GreptimeDBClient,
        "_get_client",
        lambda self: httpx.Client(
            base_url=self.config.endpoint, transport=httpx.MockTransport(_handle)
        ),
    )
    return sent


def test_tables_tool_lists_user_tables_and_databases(fake_tables_db: list[httpx.Request]) -> None:
    result = list_greptimedb_tables(**_CONFIG)
    assert result["available"] is True, result
    assert result["databases"] == ["greptime_private", "information_schema", "public", "logs"]
    assert [t["name"] for t in result["tables"]] == [
        "gen_ai_client_token_usage_bucket",
        "greptime_app_version",
        "logs",
    ]
    assert result["count"] == 3 and "truncation_note" not in result
    statement = parse_qs(fake_tables_db[-1].content.decode())["sql"][0]
    assert statement == (
        "SELECT table_schema, table_name, table_type FROM information_schema.tables "
        "WHERE table_schema NOT IN ('information_schema', 'greptime_private') "
        "ORDER BY table_schema, table_name LIMIT 100"
    )


def test_tables_tool_filters_a_schema_and_can_include_system(
    fake_tables_db: list[httpx.Request],
) -> None:
    list_greptimedb_tables(schema="lo'gs", include_system=True, **_CONFIG)
    statement = parse_qs(fake_tables_db[-1].content.decode())["sql"][0]
    assert "NOT IN ('')" in statement and "AND table_schema = 'lo''gs'" in statement


def test_tables_tool_describes_a_table_with_semantic_types(monkeypatch: pytest.MonkeyPatch) -> None:
    def _handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(HTTPStatus.OK, json=_DESCRIBE_LOGS)

    monkeypatch.setattr(
        GreptimeDBClient,
        "_get_client",
        lambda self: httpx.Client(
            base_url=self.config.endpoint, transport=httpx.MockTransport(_handle)
        ),
    )
    result = list_greptimedb_tables(table="logs.app_logs", **_CONFIG)
    assert result["table"] == "logs.app_logs" and result["column_count"] == 7
    assert result["columns"][0] == {
        "name": "time",
        "data_type": "TimestampNanosecond",
        "semantic_type": "TIMESTAMP",
        "key": "PRI",
    }
    assert {k: result["columns"][2][k] for k in ("name", "semantic_type")} == {
        "name": "severity",
        "semantic_type": "TAG",
    }


# ---------------------------------------------------------------------------
# SQL
# ---------------------------------------------------------------------------


@pytest.fixture
def fake_sql_db(monkeypatch: pytest.MonkeyPatch) -> list[httpx.Request]:
    sent: list[httpx.Request] = []

    def _handle(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(
            HTTPStatus.OK,
            json={
                "output": [
                    {
                        "records": {
                            "schema": {
                                "column_schemas": [
                                    {"name": "severity", "data_type": "String"},
                                    {"name": "n", "data_type": "Int64"},
                                    {"name": "latest", "data_type": "TimestampMillisecond"},
                                ]
                            },
                            "rows": [["ERROR", 12, 1795962501000], ["INFO", 40, 1795962521000]],
                            "total_rows": 2,
                        }
                    }
                ]
            },
        )

    monkeypatch.setattr(
        GreptimeDBClient,
        "_get_client",
        lambda self: httpx.Client(
            base_url=self.config.endpoint, transport=httpx.MockTransport(_handle)
        ),
    )
    return sent


def test_sql_tool_bounds_an_unbounded_select_and_renders_timestamps(
    fake_sql_db: list[httpx.Request],
) -> None:
    result = query_greptimedb_sql(
        "SELECT severity, count(*) AS n, max(time) AS latest FROM logs GROUP BY severity", **_CONFIG
    )
    assert result["available"] is True, result
    assert result["row_count"] == 2 and result["truncated"] is False
    assert result["records"][0] == {
        "severity": "ERROR",
        "n": 12,
        "latest": "2026-11-29T14:28:21+00:00",
    }
    assert [c["name"] for c in result["columns"]] == ["severity", "n", "latest"]
    assert result["sql"].startswith(
        "SELECT * FROM (SELECT severity, count(*) AS n, max(time) AS latest FROM logs GROUP BY severity) AS bounded LIMIT 101"
    )


def test_sql_tool_leaves_a_bounded_statement_alone_and_flags_truncation(
    fake_sql_db: list[httpx.Request],
) -> None:
    # SHOW cannot be wrapped, so the cap is applied to the returned rows.
    result = query_greptimedb_sql(
        "SHOW TABLES FROM public", limit=1, **{**_CONFIG, "max_results": 2}
    )
    assert parse_qs(fake_sql_db[-1].content.decode())["sql"][0] == "SHOW TABLES FROM public"
    assert result["row_count"] == 1 and len(result["records"]) == 1
    assert result["truncated"] is True and result["truncation_exact"] is False
    assert "more rows may match" in result["truncation_note"]


def test_sql_tool_wraps_a_select_whose_own_limit_exceeds_the_ceiling(
    fake_sql_db: list[httpx.Request],
) -> None:
    query_greptimedb_sql("SELECT * FROM logs LIMIT 5000", **{**_CONFIG, "max_results": 50})
    statement = parse_qs(fake_sql_db[-1].content.decode())["sql"][0]
    assert statement == "SELECT * FROM (SELECT * FROM logs LIMIT 5000) AS bounded LIMIT 51"


@pytest.mark.parametrize(
    "statement",
    [
        "DELETE FROM logs",
        "SELECT * FROM logs; DROP TABLE logs",
        "SELECT * INTO out FROM logs",
        "INSERT INTO logs VALUES (1)",
        "COPY logs TO '/x'",
    ],
)
def test_sql_tool_refuses_writes_before_any_request(
    statement: str, fake_sql_db: list[httpx.Request]
) -> None:
    result = query_greptimedb_sql(statement, **_CONFIG)
    assert result["available"] is False and "only reads run here" in result["error"]
    assert fake_sql_db == []


def test_sql_tool_reports_server_errors_and_config_problems(
    fake_sql_db: list[httpx.Request],
) -> None:
    assert "not configured" in query_greptimedb_sql("SELECT 1")["error"]
    result = query_greptimedb_sql("   ", **_CONFIG)
    assert result["available"] is False
    assert fake_sql_db == []


def test_sql_evidence_mapper_cites_row_count() -> None:
    evidence: dict[str, Any] = {}
    output = {"available": True, "row_count": 3, "sql": "SELECT 1", "records": [{"1": 1}]}
    _map_query_greptimedb_sql(evidence, output, {})
    assert "3 row(s) for SELECT 1" in evidence[CATALOG_ENTRIES_KEY][-1]["summary"]
    assert evidence["greptimedb_sql_result"] is output


# ---------------------------------------------------------------------------
# Review fixes: table-name validation, filter refusal, native OTLP status, masking
# ---------------------------------------------------------------------------

_INJECTION_NAMES = [
    'logs"; DROP TABLE logs; --',
    "logs; DROP TABLE logs",
    "logs) UNION SELECT 1 --",
    "a.b.c.d",
    '"unbalanced',
    "lo`gs",
]


@pytest.mark.parametrize("name", _INJECTION_NAMES)
def test_logs_traces_and_tables_refuse_bad_table_names_before_any_request(
    name: str, fake_greptimedb: list[httpx.Request], monkeypatch: pytest.MonkeyPatch
) -> None:
    logs = query_greptimedb_logs(table=name, **_CONFIG)
    traces = query_greptimedb_traces(table=name, **_CONFIG)
    tables = list_greptimedb_tables(table=name, **_CONFIG)
    for result in (logs, traces, tables):
        assert result["available"] is False and result["error"].startswith("Invalid table name"), (
            result
        )
    assert fake_greptimedb == []


def test_logs_tool_refuses_a_filter_the_table_cannot_express(
    fake_greptimedb: list[httpx.Request], monkeypatch: pytest.MonkeyPatch
) -> None:
    # The fixture table has no `service` column, so a service filter must not
    # broaden into "all services" while citing the requested service.
    no_service = {
        "output": [
            {
                "records": {
                    "schema": _DESCRIBE_LOGS["output"][0]["records"]["schema"],
                    "rows": [
                        ["time", "TimestampNanosecond", "PRI", "NO", "", "TIMESTAMP"],
                        ["message", "String", "", "YES", "", "FIELD"],
                        ["severity", "String", "PRI", "YES", "", "TAG"],
                    ],
                    "total_rows": 3,
                }
            }
        ]
    }

    def _handle(request: httpx.Request) -> httpx.Response:
        fake_greptimedb.append(request)
        return httpx.Response(HTTPStatus.OK, json=no_service)

    monkeypatch.setattr(
        GreptimeDBClient,
        "_get_client",
        lambda self: httpx.Client(
            base_url=self.config.endpoint, transport=httpx.MockTransport(_handle)
        ),
    )
    result = query_greptimedb_logs(table="logs", service="checkout", **_CONFIG)
    assert result["available"] is False
    assert (
        "`service` filter cannot be applied" in result["error"]
        and "query_greptimedb_sql" in result["error"]
    )
    # DESCRIBE ran; the broadened SELECT never did.
    assert [parse_qs(r.content.decode())["sql"][0] for r in fake_greptimedb] == ['DESCRIBE "logs"']


def test_traces_tool_refuses_a_filter_the_table_cannot_express(
    fake_traces_db: list[httpx.Request], monkeypatch: pytest.MonkeyPatch
) -> None:
    def _no_service(request: httpx.Request) -> httpx.Response:
        fake_traces_db.append(request)
        return httpx.Response(
            HTTPStatus.OK,
            json={
                "output": [
                    {
                        "records": {
                            "schema": _DESCRIBE_TRACES["output"][0]["records"]["schema"],
                            "rows": [
                                ["start_time", "TimestampNanosecond", "PRI", "NO", "", "TIMESTAMP"],
                                ["trace_id", "String", "PRI", "YES", "", "TAG"],
                            ],
                            "total_rows": 2,
                        }
                    }
                ]
            },
        )

    monkeypatch.setattr(
        GreptimeDBClient,
        "_get_client",
        lambda self: httpx.Client(
            base_url=self.config.endpoint, transport=httpx.MockTransport(_no_service)
        ),
    )
    result = query_greptimedb_traces(service="gateway", **{**_CONFIG, "table": "spans"})
    assert result["available"] is False and "`service` filter cannot be applied" in result["error"]
    assert [parse_qs(r.content.decode())["sql"][0] for r in fake_traces_db] == ['DESCRIBE "spans"']


def test_traces_tool_marks_native_otlp_error_spans_and_their_traces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # GreptimeDB v1.x OTLP table: status lives in ``span_status_code`` as
    # ``STATUS_CODE_ERROR`` rather than an integer code or ``ERROR``.
    described = {
        "output": [
            {
                "records": {
                    "schema": _DESCRIBE_TRACES["output"][0]["records"]["schema"],
                    "rows": [
                        ["start_time", "TimestampNanosecond", "PRI", "NO", "", "TIMESTAMP"],
                        ["trace_id", "String", "PRI", "YES", "", "TAG"],
                        ["span_id", "String", "", "NO", "", "TAG"],
                        ["service_name", "String", "PRI", "YES", "", "TAG"],
                        ["span_name", "String", "", "YES", "", "TAG"],
                        ["duration_nano", "UInt64", "", "YES", "", "FIELD"],
                        ["span_status_code", "String", "", "YES", "", "TAG"],
                    ],
                    "total_rows": 7,
                }
            }
        ]
    }
    spans = {
        "output": [
            {
                "records": {
                    "schema": {
                        "column_schemas": [
                            {"name": "start_time", "data_type": "TimestampNanosecond"},
                            {"name": "trace_id", "data_type": "String"},
                            {"name": "span_id", "data_type": "String"},
                            {"name": "service_name", "data_type": "String"},
                            {"name": "span_name", "data_type": "String"},
                            {"name": "duration_nano", "data_type": "UInt64"},
                            {"name": "span_status_code", "data_type": "String"},
                        ]
                    },
                    "rows": [
                        [
                            1795962505000000000,
                            "t1",
                            "s1",
                            "gateway",
                            "GET /checkout",
                            2_500_000_000,
                            "STATUS_CODE_UNSET",
                        ],
                        [
                            1795962506000000000,
                            "t1",
                            "s2",
                            "orders",
                            "PlaceOrder",
                            900_000_000,
                            "STATUS_CODE_ERROR",
                        ],
                        [
                            1795962440000000000,
                            "t2",
                            "s3",
                            "gateway",
                            "GET /cart",
                            3_000_000_000,
                            "STATUS_CODE_OK",
                        ],
                    ],
                    "total_rows": 3,
                }
            }
        ]
    }

    def _handle(request: httpx.Request) -> httpx.Response:
        sql = parse_qs(request.content.decode())["sql"][0]
        return httpx.Response(
            HTTPStatus.OK, json=described if sql.startswith("DESCRIBE") else spans
        )

    monkeypatch.setattr(
        GreptimeDBClient,
        "_get_client",
        lambda self: httpx.Client(
            base_url=self.config.endpoint, transport=httpx.MockTransport(_handle)
        ),
    )
    result = query_greptimedb_traces(**{**_CONFIG, "table": "opentelemetry_trace"})
    assert result["available"] is True, result
    assert result["columns"]["status"] == "span_status_code"
    by_id = {trace["trace_id"]: trace for trace in result["traces"]}
    assert by_id["t1"]["error"] is True and by_id["t2"]["error"] is False
    assert [span["error"] for span in by_id["t1"]["spans"]] == [False, True]
    assert by_id["t1"]["spans"][1]["status"] == "STATUS_CODE_ERROR"


def test_tool_output_is_masked_when_the_masking_policy_is_enabled(
    fake_greptimedb: list[httpx.Request], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENSRE_MASK_ENABLED", "true")
    monkeypatch.setenv("OPENSRE_MASK_KINDS", "email,ip_address")
    rows = [
        [
            1795962501000000000,
            "login failed for admin@example.com from 10.0.0.7: token=reused",
            "ERROR",
            "checkout",
            "abc",
            "pod-2",
            500,
        ]
    ]

    def _handle(request: httpx.Request) -> httpx.Response:
        fake_greptimedb.append(request)
        sql = parse_qs(request.content.decode())["sql"][0]
        if sql.startswith("DESCRIBE"):
            return httpx.Response(HTTPStatus.OK, json=_DESCRIBE_LOGS)
        return httpx.Response(
            HTTPStatus.OK,
            json={
                "output": [
                    {
                        "records": {
                            "schema": _LOG_ROWS["output"][0]["records"]["schema"],
                            "rows": rows,
                            "total_rows": 1,
                        }
                    }
                ]
            },
        )

    monkeypatch.setattr(
        GreptimeDBClient,
        "_get_client",
        lambda self: httpx.Client(
            base_url=self.config.endpoint, transport=httpx.MockTransport(_handle)
        ),
    )
    result = query_greptimedb_logs(table="logs", **_CONFIG)
    message = result["logs"][0]["message"]
    assert "admin@example.com" not in message and "10.0.0.7" not in message
    assert "<EMAIL_" in message and "<IP_ADDRESS_" in message
    assert result["error_logs"][0]["message"] == message
    # The same masking reaches the evidence catalog via the mapper.
    evidence: dict[str, Any] = {}
    _map_query_greptimedb_logs(evidence, result, {"limit": 50})
    assert "admin@example.com" not in json.dumps(evidence[CATALOG_ENTRIES_KEY])

    monkeypatch.setenv("OPENSRE_MASK_ENABLED", "false")
    result = query_greptimedb_logs(table="logs", **_CONFIG)
    assert "admin@example.com" in result["logs"][0]["message"]


def test_sql_and_metrics_outputs_are_masked_too(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENSRE_MASK_ENABLED", "true")
    monkeypatch.setenv("OPENSRE_MASK_KINDS", "email")

    def _handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            HTTPStatus.OK,
            json={
                "output": [
                    {
                        "records": {
                            "schema": {
                                "column_schemas": [{"name": "a@b.co", "data_type": "String"}]
                            },
                            "rows": [["c@d.co"]],
                            "total_rows": 1,
                        }
                    }
                ]
            },
        )

    monkeypatch.setattr(
        GreptimeDBClient,
        "_get_client",
        lambda self: httpx.Client(
            base_url=self.config.endpoint, transport=httpx.MockTransport(_handle)
        ),
    )
    # Column names are model/server-written text too: keys are masked, not only values.
    sql = query_greptimedb_sql('SELECT email AS "a@b.co" FROM users', **_CONFIG)
    assert sql["records"] == [{"<EMAIL_0>": "<EMAIL_1>"}] or (
        list(sql["records"][0]) != ["a@b.co"] and "c@d.co" not in json.dumps(sql["records"])
    )
    assert "a@b.co" not in json.dumps(sql) and "c@d.co" not in json.dumps(sql)

    class _Backend:
        def query_metrics(self, **_kwargs: Any) -> dict[str, Any]:
            return {
                "success": True,
                "series": [{"metric": {"owner": "x@y.co"}, "values": [[1, "1"]]}],
            }

    metrics = query_greptimedb_metrics("up", greptimedb_backend=_Backend(), **_CONFIG)
    assert metrics["series"][0]["metric"]["owner"].startswith("<EMAIL_")
    assert metrics["summary"][0]["labels"]["owner"] == metrics["series"][0]["metric"]["owner"]
    assert "x@y.co" not in json.dumps(metrics)


def test_client_always_sends_basic_auth_from_the_configured_pair() -> None:
    with GreptimeDBClient(GreptimeDBConfig(**_CREDS)) as client:
        expected = "Basic " + base64.b64encode(b"greptime:pw").decode("ascii")
        assert client._headers() == {"Authorization": expected}
    with GreptimeDBClient(GreptimeDBConfig(**{**_CREDS, "password": ""})) as anonymous:
        # A half pair is never "configured", so tools refuse before reaching the client.
        assert anonymous.is_configured is False


# ---------------------------------------------------------------------------
# Review round 2: investigation-scoped masking, masked failures, env fallback,
# exact SQL truncation, unknown trace roots
# ---------------------------------------------------------------------------


class _Session:
    def __init__(self) -> None:
        self.masking_map: dict[str, str] = {}


def test_masking_placeholders_are_stable_across_tool_results(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two tool results in one investigation never give different hosts the same placeholder."""
    from integrations.greptimedb.output_masking import reset_masking_for_tests

    monkeypatch.setenv("OPENSRE_MASK_ENABLED", "true")
    monkeypatch.setenv("OPENSRE_MASK_KINDS", "hostname,ip_address")
    reset_masking_for_tests()

    def _logs_with(host: str) -> str:
        rows = [
            [
                1795962501000000000,
                f"connection from {host} refused",
                "ERROR",
                "checkout",
                "abc",
                host,
                500,
            ]
        ]

        def _handle(request: httpx.Request) -> httpx.Response:
            sql = parse_qs(request.content.decode())["sql"][0]
            if sql.startswith("DESCRIBE"):
                return httpx.Response(HTTPStatus.OK, json=_DESCRIBE_LOGS)
            return httpx.Response(
                HTTPStatus.OK,
                json={
                    "output": [
                        {
                            "records": {
                                "schema": _LOG_ROWS["output"][0]["records"]["schema"],
                                "rows": rows,
                                "total_rows": 1,
                            }
                        }
                    ]
                },
            )

        monkeypatch.setattr(
            GreptimeDBClient,
            "_get_client",
            lambda self: httpx.Client(
                base_url=self.config.endpoint, transport=httpx.MockTransport(_handle)
            ),
        )
        return str(query_greptimedb_logs(table="logs", **_CONFIG)["logs"][0]["host"])

    # The first call sees host-a, a second call sees host-b → distinct placeholders; host-a again → same.
    first = _logs_with("host-a.prod.internal")
    second = _logs_with("host-b.prod.internal")
    again = _logs_with("host-a.prod.internal")
    assert first != second and first == again
    assert first.startswith("<HOSTNAME_") and second.startswith("<HOSTNAME_")
    assert "host-a.prod.internal" not in first + second


def test_masking_without_an_enabled_policy_is_the_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    from integrations.greptimedb.output_masking import (
        current_masking_rules,
        reset_masking_for_tests,
    )

    monkeypatch.setenv("OPENSRE_MASK_ENABLED", "false")
    # A malformed extra regex must not break tools when masking is off (the policy is never parsed).
    monkeypatch.setenv("OPENSRE_MASK_EXTRA_REGEX", '{"bad": "("}')
    reset_masking_for_tests()
    rules = current_masking_rules()
    assert rules.mask("host-a.prod.internal") == "host-a.prod.internal"
    assert rules.mask_value({"k": ["x@y.co"]}) == {"k": ["x@y.co"]}


def test_misconfigured_masking_fails_closed_inside_the_tool_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from integrations.greptimedb.output_masking import (
        MaskingMisconfiguredError,
        reset_masking_for_tests,
    )

    monkeypatch.setenv("OPENSRE_MASK_ENABLED", "true")
    monkeypatch.setenv("OPENSRE_MASK_EXTRA_REGEX", '{"bad": "("}')
    reset_masking_for_tests()
    with pytest.raises(MaskingMisconfiguredError, match="misconfigured"):
        query_greptimedb_logs(
            table="logs", **_CONFIG
        )  # the tool body masks its result; the executor turns this into a tool error


@pytest.mark.parametrize(
    ("statement", "fragment"),
    [
        ("DELETE FROM users -- admin@example.com", "admin@example.com"),
        ("SELECT * FROM public.__missing_admin@example.com__", "admin@example.com"),
    ],
)
def test_sql_failure_envelopes_are_masked(
    statement: str, fragment: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENSRE_MASK_ENABLED", "true")
    monkeypatch.setenv("OPENSRE_MASK_KINDS", "email")

    def _handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            HTTPStatus.BAD_REQUEST,
            json={
                "code": 4001,
                "error": "Failed to plan SQL: Table not found: public.__missing_admin@example.com__",
            },
        )

    monkeypatch.setattr(
        GreptimeDBClient,
        "_get_client",
        lambda self: httpx.Client(
            base_url=self.config.endpoint, transport=httpx.MockTransport(_handle)
        ),
    )
    result = query_greptimedb_sql(statement, **_CONFIG)
    assert result["available"] is False
    dumped = json.dumps(result)
    assert fragment not in dumped and "<EMAIL_" in dumped


def test_trace_citation_masks_the_raw_filter(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENSRE_MASK_ENABLED", "true")
    monkeypatch.setenv("OPENSRE_MASK_KINDS", "email,service_name")
    evidence: dict[str, Any] = {}
    traces = [{"trace_id": "t", "error": False, "span_count": 1, "service": "<SERVICE_NAME_0>"}]
    _map_query_greptimedb_traces(
        evidence,
        {"available": True, "traces": traces, "span_count": 1},
        {"service": "billing-admin@example.com"},
    )
    summary = evidence[CATALOG_ENTRIES_KEY][-1]["summary"]
    assert "billing-admin@example.com" not in summary and "for <" in summary


def test_store_record_keeps_precedence_while_env_fills_omitted_optional_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reviewer's scenario: four-field store record + env table/cap/CA settings."""
    from integrations._catalog_impl import resolve_effective_integrations

    for name in (
        "GREPTIMEDB_LOGS_TABLE",
        "GREPTIMEDB_TRACES_TABLE",
        "GREPTIMEDB_MAX_RESULTS",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GREPTIMEDB_LOGS_TABLE", "service_logs")
    monkeypatch.setenv("GREPTIMEDB_MAX_RESULTS", "5")
    monkeypatch.setenv("GREPTIMEDB_TIMEOUT_SECONDS", "2.5")
    record: dict[str, Any] = {
        "id": "rec-store",
        "service": "greptimedb",
        "status": "active",
        "credentials": {**_CREDS},
    }
    resolved = resolve_effective_integrations(
        store_integrations=[record], env_integrations=[], remote_integrations=[]
    )
    config = resolved["greptimedb"]["config"]
    assert config["logs_table"] == "service_logs"
    assert config["max_results"] == 5
    assert config["timeout_seconds"] == 2.5
    assert config["username"] == "greptime" and config["database"] == "public"
    # The record still wins for a field it holds.
    record["credentials"]["logs_table"] = "store_table"
    resolved = resolve_effective_integrations(
        store_integrations=[record], env_integrations=[], remote_integrations=[]
    )
    assert resolved["greptimedb"]["config"]["logs_table"] == "store_table"


def test_sql_tool_reports_truncation_exactly_with_one_lookahead_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _server(rows: list[list[Any]]) -> Callable[[httpx.Request], httpx.Response]:
        def _handle(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                HTTPStatus.OK,
                json={
                    "output": [
                        {
                            "records": {
                                "schema": {"column_schemas": [{"name": "n", "data_type": "Int64"}]},
                                "rows": rows,
                                "total_rows": len(rows),
                            }
                        }
                    ]
                },
            )

        return _handle

    def _client(handler: Callable[[httpx.Request], httpx.Response]) -> None:
        monkeypatch.setattr(
            GreptimeDBClient,
            "_get_client",
            lambda self: httpx.Client(
                base_url=self.config.endpoint, transport=httpx.MockTransport(handler)
            ),
        )

    # limit=1: the guard asks for LIMIT 2, the server returns both rows → one kept, exactly truncated.
    _client(_server([[1], [2]]))
    capped = query_greptimedb_sql("SELECT n FROM t", limit=1, **{**_CONFIG, "max_results": 1})
    assert capped["row_count"] == 1 and capped["records"] == [{"n": 1}]
    assert capped["truncated"] is True and capped["truncation_exact"] is True
    assert "more than 1 rows match" in capped["truncation_note"]

    # Exactly one matching row: no lookahead row came back, so the result is complete.
    _client(_server([[1]]))
    exact = query_greptimedb_sql("SELECT n FROM t", limit=1, **{**_CONFIG, "max_results": 1})
    assert (
        exact["row_count"] == 1 and exact["truncated"] is False and "truncation_note" not in exact
    )


def test_traces_tool_leaves_root_fields_unknown_when_the_root_was_not_returned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A service filter returns only the downstream child span of trace t9.
    described = {
        "output": [
            {
                "records": {
                    "schema": _DESCRIBE_TRACES["output"][0]["records"]["schema"],
                    "rows": _DESCRIBE_TRACES["output"][0]["records"]["rows"],
                    "total_rows": 8,
                }
            }
        ]
    }
    child_only = {
        "output": [
            {
                "records": {
                    "schema": {
                        "column_schemas": [
                            {"name": f, "data_type": t}
                            for f, t in (
                                ("start_time", "TimestampNanosecond"),
                                ("trace_id", "String"),
                                ("span_id", "String"),
                                ("parent_span_id", "String"),
                                ("service_name", "String"),
                                ("span_name", "String"),
                                ("duration_nano", "UInt64"),
                                ("status_code", "String"),
                            )
                        ]
                    },
                    "rows": [
                        [
                            1795962506000000000,
                            "t9",
                            "s2",
                            "s1",
                            "orders",
                            "PlaceOrder",
                            900_000_000,
                            "OK",
                        ]
                    ],
                    "total_rows": 1,
                }
            }
        ]
    }

    def _handle(request: httpx.Request) -> httpx.Response:
        sql = parse_qs(request.content.decode())["sql"][0]
        return httpx.Response(
            HTTPStatus.OK, json=described if sql.startswith("DESCRIBE") else child_only
        )

    monkeypatch.setattr(
        GreptimeDBClient,
        "_get_client",
        lambda self: httpx.Client(
            base_url=self.config.endpoint, transport=httpx.MockTransport(_handle)
        ),
    )
    result = query_greptimedb_traces(
        service="orders", **{**_CONFIG, "table": "opentelemetry_trace"}
    )
    assert result["available"] is True and result["trace_count"] == 1
    trace = result["traces"][0]
    assert trace["root_observed"] is False
    assert trace["root_span"] is None and trace["service"] is None and trace["duration_ms"] is None
    assert trace["span_count"] == 1 and "root span not in the result" in trace["note"]
    assert "truncation_note" not in result  # a complete page, yet the root is simply not in it


@pytest.mark.parametrize(
    ("parent_rows", "root_observed", "note_fragment"),
    [
        # No parent-span column at all: a root cannot be told from a child.
        (None, False, "no parent-span column"),
        # Parent column present but every returned span has a (non-zero) parent: filtered children.
        ([["s2", "s1"]], False, "root span not in the result"),
        # All-zero parent id is how some exporters mark the root.
        ([["s2", "0" * 16]], True, None),
    ],
)
def test_trace_root_is_inferred_only_from_a_known_root_parent(
    parent_rows: list[list[str]] | None, root_observed: bool, note_fragment: str | None
) -> None:
    span_rows = [
        ["start_time", "TimestampNanosecond", "PRI", "NO", "", "TIMESTAMP"],
        ["trace_id", "String", "PRI", "YES", "", "TAG"],
        ["span_id", "String", "", "NO", "", "TAG"],
        ["service_name", "String", "PRI", "YES", "", "TAG"],
        ["span_name", "String", "", "YES", "", "TAG"],
        ["duration_nano", "UInt64", "", "YES", "", "FIELD"],
    ]
    columns = ["start_time", "trace_id", "span_id", "service_name", "span_name", "duration_nano"]
    if parent_rows is not None:
        span_rows.insert(3, ["parent_span_id", "String", "", "YES", "", "TAG"])
        columns.insert(3, "parent_span_id")
    described = {
        "output": [
            {
                "records": {
                    "schema": _DESCRIBE_TRACES["output"][0]["records"]["schema"],
                    "rows": span_rows,
                    "total_rows": len(span_rows),
                }
            }
        ]
    }
    values: list[Any] = [1795962506000000000, "t9", "s2", "orders", "PlaceOrder", 900_000_000]
    if parent_rows is not None:
        values.insert(3, parent_rows[0][1])
    spans = {
        "output": [
            {
                "records": {
                    "schema": {
                        "column_schemas": [
                            {"name": c, "data_type": t}
                            for c, t in zip(
                                columns,
                                [
                                    "TimestampNanosecond",
                                    "String",
                                    "String",
                                    "String",
                                    "String",
                                    "String",
                                    "UInt64",
                                ][: len(columns)],
                            )
                        ]
                    },
                    "rows": [values],
                    "total_rows": 1,
                }
            }
        ]
    }

    def _handle(request: httpx.Request) -> httpx.Response:
        sql = parse_qs(request.content.decode())["sql"][0]
        return httpx.Response(
            HTTPStatus.OK, json=described if sql.startswith("DESCRIBE") else spans
        )

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            GreptimeDBClient,
            "_get_client",
            lambda self: httpx.Client(
                base_url=self.config.endpoint, transport=httpx.MockTransport(_handle)
            ),
        )
        result = query_greptimedb_traces(**{**_CONFIG, "table": "opentelemetry_trace"})
    assert result["available"] is True, result
    trace = result["traces"][0]
    assert trace["root_observed"] is root_observed
    if root_observed:
        assert trace["root_span"] == "PlaceOrder" and trace["service"] == "orders"
    else:
        assert (
            trace["root_span"] is None and trace["service"] is None and trace["duration_ms"] is None
        )
        assert note_fragment is not None and note_fragment in trace["note"]


def test_traces_null_parent_id_marks_a_root_when_the_column_is_known() -> None:
    # GreptimeDB's OTLP table writes ``parent_span_id IS NULL`` for roots.
    columns = resolve_trace_columns(
        [
            ColumnInfo("timestamp", "TimestampNanosecond", "TIMESTAMP"),
            ColumnInfo("trace_id", "String", "FIELD"),
            ColumnInfo("span_id", "String", "FIELD"),
            ColumnInfo("parent_span_id", "String", "FIELD"),
            ColumnInfo("service_name", "String", "TAG"),
            ColumnInfo("span_name", "String", "FIELD"),
            ColumnInfo("duration_nano", "Int64", "FIELD"),
            ColumnInfo("span_status_code", "String", "FIELD"),
        ]
    )
    records = [
        {
            "timestamp": 5,
            "trace_id": "t",
            "span_id": "root",
            "parent_span_id": None,
            "service_name": "frontend",
            "span_name": "GET /cart",
            "duration_nano": 1_000_000,
            "span_status_code": "STATUS_CODE_UNSET",
        },
        {
            "timestamp": 6,
            "trace_id": "t",
            "span_id": "child",
            "parent_span_id": "root",
            "service_name": "cart",
            "span_name": "GetCart",
            "duration_nano": 500_000,
            "span_status_code": "STATUS_CODE_ERROR",
        },
    ]
    traces = group_spans_into_traces(
        records, columns, {"timestamp": "TimestampNanosecond"}, limit=10
    )
    trace = traces[0]
    assert trace["root_observed"] is True
    assert (
        trace["root_span"] == "GET /cart"
        and trace["service"] == "frontend"
        and trace["duration_ms"] == 1.0
    )
    assert trace["error"] is True
    assert [span["parent_known"] for span in trace["spans"]] == [True, True]
    assert trace["spans"][0]["parent_span_id"] is None  # faithful: null in the data


def test_logs_tool_reads_service_from_resource_attributes_for_otlp_tables(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    described = {
        "output": [
            {
                "records": {
                    "schema": _DESCRIBE_LOGS["output"][0]["records"]["schema"],
                    "rows": [
                        ["timestamp", "TimestampNanosecond", "PRI", "NO", "", "TIMESTAMP"],
                        ["trace_id", "String", "", "YES", "", "FIELD"],
                        ["severity_text", "String", "", "YES", "", "FIELD"],
                        ["body", "String", "", "YES", "", "FIELD"],
                        ["log_attributes", "Json", "", "YES", "", "FIELD"],
                        ["resource_attributes", "Json", "", "YES", "", "FIELD"],
                    ],
                    "total_rows": 6,
                }
            }
        ]
    }
    rows = {
        "output": [
            {
                "records": {
                    "schema": {
                        "column_schemas": [
                            {"name": "timestamp", "data_type": "TimestampNanosecond"},
                            {"name": "trace_id", "data_type": "String"},
                            {"name": "severity_text", "data_type": "String"},
                            {"name": "body", "data_type": "String"},
                            {"name": "log_attributes", "data_type": "Json"},
                            {"name": "resource_attributes", "data_type": "Json"},
                        ]
                    },
                    "rows": [
                        [
                            1795962501000000000,
                            "abc",
                            "Error",
                            "failed to reserve cart",
                            {"http.method": "GET"},
                            {"service.name": "cart", "service.namespace": "opentelemetry-demo"},
                        ]
                    ],
                    "total_rows": 1,
                }
            }
        ]
    }
    sent: list[httpx.Request] = []

    def _handle(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        sql = parse_qs(request.content.decode())["sql"][0]
        return httpx.Response(HTTPStatus.OK, json=described if sql.startswith("DESCRIBE") else rows)

    monkeypatch.setattr(
        GreptimeDBClient,
        "_get_client",
        lambda self: httpx.Client(
            base_url=self.config.endpoint, transport=httpx.MockTransport(_handle)
        ),
    )
    result = query_greptimedb_logs(
        table="public.opentelemetry_logs", service="cart", severity="ERROR", **_CONFIG
    )
    assert result["available"] is True, result
    assert (
        result["columns"]["service"] is None
        and result["columns"]["service_json"] == "resource_attributes"
    )
    assert result["logs"][0]["service"] == "cart"
    assert result["logs"][0]["severity"] == "ERROR"
    assert result["error_logs"][0]["message"] == "failed to reserve cart"
    statement = parse_qs(sent[-1].content.decode())["sql"][0]
    assert "json_get_string(\"resource_attributes\", '$.\"service.name\"') = 'cart'" in statement


# ---------------------------------------------------------------------------
# Review round 4: instance selection, masked discovery, exact status, point budget, windows
# ---------------------------------------------------------------------------

_TWO_INSTANCES = {
    "greptimedb": {**_CREDS, "connection_verified": True, "integration_id": "prod"},
    "_all_greptimedb_instances": [
        {
            "name": "prod",
            "tags": {},
            "config": {
                **_CREDS,
                "logs_table": "prod_logs",
                "traces_table": "prod_spans",
                "max_results": 100,
            },
            "integration_id": "prod",
        },
        {
            "name": "staging",
            "tags": {},
            "config": {
                **_CREDS,
                "endpoint": "http://staging.greptimedb.test:4000",
                "database": "staging",
                "logs_table": "stage_logs",
                "traces_table": "stage_spans",
                "max_results": 3,
            },
            "integration_id": "staging",
        },
    ],
}


def _routing_client(monkeypatch: pytest.MonkeyPatch, hits: list[tuple[str, str]]) -> None:
    """Capture ``(host, sql)`` per request; serve valid record sets for any table."""

    def _handle(request: httpx.Request) -> httpx.Response:
        form = parse_qs(request.content.decode())
        if "sql" not in form:  # PromQL is a GET with query parameters
            hits.append((request.url.host, f"PROMQL {request.url.params.get('query', '')}"))
            return httpx.Response(HTTPStatus.OK, json=_PROMQL_RANGE)
        sql = form["sql"][0]
        hits.append((request.url.host, sql))
        if sql.startswith("DESCRIBE"):
            return httpx.Response(HTTPStatus.OK, json=_DESCRIBE_LOGS)
        return httpx.Response(
            HTTPStatus.OK,
            json={
                "output": [
                    {
                        "records": {
                            "schema": _LOG_ROWS["output"][0]["records"]["schema"],
                            "rows": [],
                            "total_rows": 0,
                        }
                    }
                ]
            },
        )

    monkeypatch.setattr(
        GreptimeDBClient,
        "_get_client",
        lambda self: httpx.Client(
            base_url=self.config.endpoint, transport=httpx.MockTransport(_handle)
        ),
    )


@pytest.mark.parametrize(
    "tool_name",
    [
        "query_greptimedb_logs",
        "query_greptimedb_traces",
        "query_greptimedb_metrics",
        "list_greptimedb_tables",
        "query_greptimedb_sql",
    ],
)
def test_every_tool_routes_a_named_instance_and_refuses_unknown_names(
    tool_name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reviewer's scenario: differently configured instances, no explicit ``table``.

    Host, table and LIMIT must all come from the *selected* instance.
    """
    hits: list[tuple[str, str]] = []
    _routing_client(monkeypatch, hits)
    registered = _registered(tool_name)
    params = registered.extract_params(_TWO_INSTANCES)
    index = params["_instances"]
    assert set(index.instances) == {"prod", "staging"} and index.problem is None
    assert "_instances" not in registered.public_input_schema.get("properties", {})
    assert "instance" in registered.public_input_schema["properties"]
    assert "table" not in params  # the table follows the selected instance, not the first one

    model_args = {
        "query_greptimedb_logs": {},
        "query_greptimedb_traces": {},
        "query_greptimedb_metrics": {"query": "up"},
        "list_greptimedb_tables": {},
        "query_greptimedb_sql": {"sql": "SELECT 1"},
    }[tool_name]

    second = registered.run(**{**params, **model_args, "instance": "staging"})
    assert second["available"] is True, second
    assert second["instance"] == "staging"
    assert hits and all(host == "staging.greptimedb.test" for host, _sql in hits), hits
    statements = [sql for _host, sql in hits]
    if tool_name == "query_greptimedb_logs":
        assert 'DESCRIBE "stage_logs"' in statements, statements
        assert any('"stage_logs"' in sql and "LIMIT 4" in sql for sql in statements), (
            statements
        )  # cap 3 + lookahead
    if tool_name == "query_greptimedb_traces":
        assert 'DESCRIBE "stage_spans"' in statements, statements
        assert any('"stage_spans"' in sql and "LIMIT 3" in sql for sql in statements), statements
    if tool_name == "query_greptimedb_sql":
        assert statements[-1].endswith("LIMIT 4"), statements  # cap 3 + one lookahead row

    hits.clear()
    unknown = registered.run(**{**params, **model_args, "instance": "dev"})
    assert unknown["available"] is False
    assert (
        "Unknown GreptimeDB instance 'dev'" in unknown["error"]
        and "prod, staging" in unknown["error"]
    )
    assert hits == []  # refused before any request; never answered from the default instance

    hits.clear()
    default = registered.run(**{**params, **model_args, "limit": 500})  # above every ceiling
    assert default["available"] is True and default["instance"] == "prod"
    assert hits and all(host == "greptimedb.test" for host, _sql in hits), hits
    if tool_name == "query_greptimedb_logs":
        assert any(
            '"prod_logs"' in sql and "LIMIT 101" in sql for sql in (_sql for _h, _sql in hits)
        ), hits  # ceiling 100 + lookahead

    # An explicit table still wins over the instance's configured one.
    hits.clear()
    if tool_name == "query_greptimedb_logs":
        explicit = registered.run(**{**params, "instance": "staging", "table": "public.custom"})
        assert explicit["available"] is True, explicit
        assert 'DESCRIBE "public"."custom"' in [sql for _h, sql in hits]


def test_duplicate_instance_names_refuse_every_call(monkeypatch: pytest.MonkeyPatch) -> None:
    hits: list[tuple[str, str]] = []
    _routing_client(monkeypatch, hits)
    sources = {
        "greptimedb": {**_CREDS, "connection_verified": True},
        "_all_greptimedb_instances": [
            {"name": "prod", "tags": {}, "config": {**_CREDS}, "integration_id": "a"},
            {
                "name": "PROD",
                "tags": {},
                "config": {**_CREDS, "endpoint": "http://other.test:4000"},
                "integration_id": "b",
            },
        ],
    }
    registered = _registered("query_greptimedb_sql")
    params = registered.extract_params(sources)
    assert "duplicate" in params["_instances"].problem
    for instance in (None, "prod"):
        out = registered.run(
            **{**params, "sql": "SELECT 1", **({"instance": instance} if instance else {})}
        )
        assert out["available"] is False and "duplicate instance names" in out["error"], out
    assert hits == []
    # Two unnamed entries both become ``default``: also a duplicate.
    unnamed = {
        "greptimedb": {**_CREDS, "connection_verified": True},
        "_all_greptimedb_instances": [
            {"name": "", "config": {**_CREDS}},
            {"name": "", "config": {**_CREDS, "endpoint": "http://other.test:4000"}},
        ],
    }
    assert "duplicate" in registered.extract_params(unnamed)["_instances"].problem


def test_instances_from_sources_reads_both_dict_and_classified_model_configs() -> None:
    from integrations.greptimedb.instances import instances_from_sources

    classified = GreptimeDBConfig(**{**_CREDS, "endpoint": "http://staging.greptimedb.test:4000"})
    sources: dict[str, Any] = {
        "greptimedb": {**_CREDS, "connection_verified": True},
        "_all_greptimedb_instances": [
            {"name": "prod", "tags": {}, "config": {**_CREDS}, "integration_id": "prod"},
            {"name": "staging", "tags": {}, "config": classified, "integration_id": "staging"},
        ],
    }
    instances = instances_from_sources(sources).instances
    assert instances["staging"]["endpoint"] == "http://staging.greptimedb.test:4000"
    assert instances["staging"]["password"] == "pw"
    assert instances["staging"]["max_results"] == 100
    assert instances["staging"]["timeout_seconds"] == 10.0
    assert instances["staging"]["logs_table"] == "opentelemetry_logs"
    # A single flat instance (no _all_ list) is synthesised under the default name.
    flat = instances_from_sources({"greptimedb": {**_CREDS, "connection_verified": True}})
    assert flat.instances["default"]["endpoint"] == _CREDS["endpoint"]


def test_evidence_cites_the_named_instance_for_listing_and_describing() -> None:
    output = {
        "available": True,
        "instance": "staging",
        "tables": [{"schema": "public", "name": "t", "type": "BASE TABLE"}],
        "schema": "public",
    }
    evidence: dict[str, Any] = {}
    _map_list_greptimedb_tables(evidence, output, {})
    assert (
        evidence[CATALOG_ENTRIES_KEY][-1]["summary"] == "1 table(s) in public on instance staging"
    )
    described = {
        "available": True,
        "instance": "staging",
        "table": "public.orders",
        "columns": [{"name": "a"}, {"name": "b"}],
        "column_count": 2,
    }
    evidence = {}
    _map_list_greptimedb_tables(evidence, described, {})
    assert evidence[CATALOG_ENTRIES_KEY][-1]["summary"] == (
        "2 column(s) of public.orders on instance staging"
    )
    default = {
        "available": True,
        "instance": "default",
        "table": "public.orders",
        "columns": [{"name": "a"}],
        "column_count": 1,
    }
    evidence = {}
    _map_list_greptimedb_tables(evidence, default, {})
    assert evidence[CATALOG_ENTRIES_KEY][-1]["summary"] == "1 column(s) of public.orders"


def test_metrics_step_is_coarsened_to_a_point_budget_before_the_request() -> None:
    from integrations.greptimedb.time_window import TimeWindow, relative_window
    from integrations.greptimedb.tools.query_greptimedb_metrics_tool.tool import (
        MAX_PROMQL_POINTS,
        effective_step_for,
    )

    week = relative_window(7 * 24 * 60)
    assert (
        effective_step_for(week, 1) >= 31
    )  # ~605,000 evaluations at 1s would be requested otherwise
    assert effective_step_for(relative_window(60), 60) == 60  # already within budget: untouched
    # Boundary: the PromQL end is inclusive, so exactly MAX points fit in MAX-1 seconds…
    base = datetime(2026, 12, 7, tzinfo=UTC)
    exact = TimeWindow(
        start=base, end=base + timedelta(seconds=MAX_PROMQL_POINTS - 1, microseconds=0)
    )
    assert effective_step_for(exact, 1) == 1  # floor((MAX-1)/1) + 1 = MAX points: allowed
    one_more = TimeWindow(start=base, end=base + timedelta(seconds=MAX_PROMQL_POINTS))
    assert effective_step_for(one_more, 1) == 2  # MAX + 1 points at 1s: coarsened
    # Subsecond windows stay visible to the budget through exact seconds.
    sub = TimeWindow(
        start=datetime(2026, 12, 7, 14, 5, 0, 100000, tzinfo=UTC),
        end=datetime(2026, 12, 7, 14, 5, 0, 900000, tzinfo=UTC),
    )
    assert 0 < sub.exact_seconds < 1 and effective_step_for(sub, 1) == 1

    captured: list[httpx.Request] = []

    def _handle(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(HTTPStatus.OK, json=_PROMQL_RANGE)

    mp = pytest.MonkeyPatch()
    try:
        mp.setattr(
            GreptimeDBClient,
            "_get_client",
            lambda self: httpx.Client(
                base_url=self.config.endpoint, transport=httpx.MockTransport(_handle)
            ),
        )
        result = query_greptimedb_metrics(
            "up", time_range_minutes=7 * 24 * 60, step_seconds=1, **_CONFIG
        )
    finally:
        mp.undo()
    assert result["available"] is True
    assert result["step_seconds"] >= 31 and "step coarsened from 1s" in result["truncation_note"]
    assert captured[0].url.params["step"] == f"{result['step_seconds']}s"


def test_logs_and_traces_accept_an_absolute_window_and_reject_inconsistent_ones(
    fake_greptimedb: list[httpx.Request],
) -> None:
    result = query_greptimedb_logs(
        table="logs", start="2026-12-07T14:05:00Z", end="2026-12-07T14:20:00Z", **_CONFIG
    )
    assert result["available"] is True, result
    assert result["window"] == "2026-12-07T14:05:00+00:00 to 2026-12-07T14:20:00+00:00"
    statement = parse_qs(fake_greptimedb[-1].content.decode())["sql"][0]
    assert "\"time\" >= '2026-12-07 14:05:00' AND \"time\" < '2026-12-07 14:20:00'" in statement, (
        statement
    )
    assert "time_range_minutes" not in set(result)

    # A subsecond window keeps its fractional bounds instead of collapsing to an impossible one.
    sub = query_greptimedb_logs(
        table="logs", start="2026-12-07T14:05:00.100Z", end="2026-12-07T14:05:00.900Z", **_CONFIG
    )
    assert sub["available"] is True, sub
    statement = parse_qs(fake_greptimedb[-1].content.decode())["sql"][0]
    assert (
        "\"time\" >= '2026-12-07 14:05:00.100000' AND \"time\" < '2026-12-07 14:05:00.900000'"
        in statement
    ), statement

    bad = query_greptimedb_logs(table="logs", end="2026-12-07T14:20:00Z", **_CONFIG)
    assert bad["available"] is False and "`start` is required" in bad["error"]
    inverted = query_greptimedb_logs(
        table="logs", start="2026-12-07T14:20:00Z", end="2026-12-07T14:05:00Z", **_CONFIG
    )
    assert inverted["available"] is False and "before `end`" in inverted["error"]


def test_tables_listing_is_masked_including_its_citation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENSRE_MASK_ENABLED", "true")
    monkeypatch.setenv("OPENSRE_MASK_KINDS", "hostname")

    def _handle(request: httpx.Request) -> httpx.Response:
        sql = parse_qs(request.content.decode())["sql"][0]
        if sql == "SHOW DATABASES":
            return httpx.Response(
                HTTPStatus.OK,
                json={
                    "output": [
                        {
                            "records": {
                                "schema": {
                                    "column_schemas": [{"name": "Database", "data_type": "String"}]
                                },
                                "rows": [["public"]],
                                "total_rows": 1,
                            }
                        }
                    ]
                },
            )
        return httpx.Response(
            HTTPStatus.OK,
            json={
                "output": [
                    {
                        "records": {
                            "schema": _TABLES_SCHEMA,
                            "rows": [["ip-10-0-0-7.ec2.internal", "orders", "BASE TABLE"]],
                            "total_rows": 1,
                        }
                    }
                ]
            },
        )

    monkeypatch.setattr(
        GreptimeDBClient,
        "_get_client",
        lambda self: httpx.Client(
            base_url=self.config.endpoint, transport=httpx.MockTransport(_handle)
        ),
    )
    result = list_greptimedb_tables(schema="ip-10-0-0-7.ec2.internal", **_CONFIG)
    assert result["available"] is True
    assert result["schema"] == "<HOSTNAME_0>"  # the requested schema is masked in the output
    assert result["tables"] == [{"schema": "<HOSTNAME_0>", "name": "orders", "type": "BASE TABLE"}]
    assert "ip-10-0-0-7" not in json.dumps(result)
    evidence: dict[str, Any] = {}
    _map_list_greptimedb_tables(evidence, result, {})
    assert "ip-10-0-0-7" not in json.dumps(evidence[CATALOG_ENTRIES_KEY])
    assert "<HOSTNAME_0>" in evidence[CATALOG_ENTRIES_KEY][-1]["summary"]


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("200", False),  # a custom HTTP-ish status is not an OTel error code
        (200, False),
        ("STATUS_CODE_ERROR", True),
        ("status_code_error", True),
        (2, True),
        ("2", True),
        ("ERROR", True),
        ("STATUS_CODE_OK", False),
        ("STATUS_CODE_UNSET", False),
        (True, True),
        (False, False),
        (None, False),
    ],
)
def test_trace_error_status_matching_is_exact(value: Any, expected: bool) -> None:
    from integrations.greptimedb.tools.query_greptimedb_traces_tool.tool import _is_error

    assert _is_error(value) is expected


# ---------------------------------------------------------------------------
# Greptile review: placeholder round trip, log limit, lookahead, response bounds
# ---------------------------------------------------------------------------


def test_masked_placeholders_are_restored_on_the_way_back_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Masked discovery output names a schema ``<HOSTNAME_0>``; the follow-up call must target the real one."""
    from integrations.greptimedb.output_masking import reset_masking_for_tests

    monkeypatch.setenv("OPENSRE_MASK_ENABLED", "true")
    monkeypatch.setenv("OPENSRE_MASK_KINDS", "hostname")
    reset_masking_for_tests()
    real = "ip-10-0-0-7.ec2.internal"
    seen: list[str] = []

    def _handle(request: httpx.Request) -> httpx.Response:
        sql = parse_qs(request.content.decode())["sql"][0]
        seen.append(sql)
        if sql.startswith("SHOW"):
            return httpx.Response(
                HTTPStatus.OK,
                json={
                    "output": [
                        {
                            "records": {
                                "schema": {
                                    "column_schemas": [{"name": "Database", "data_type": "String"}]
                                },
                                "rows": [["public"]],
                                "total_rows": 1,
                            }
                        }
                    ]
                },
            )
        if "information_schema" in sql:
            unfiltered = "table_schema = " not in sql
            rows = [[real, "orders", "BASE TABLE"]] if unfiltered or real in sql else []
            return httpx.Response(
                HTTPStatus.OK,
                json={
                    "output": [
                        {
                            "records": {
                                "schema": _TABLES_SCHEMA,
                                "rows": rows,
                                "total_rows": len(rows),
                            }
                        }
                    ]
                },
            )
        return httpx.Response(HTTPStatus.OK, json=_DESCRIBE_LOGS)

    monkeypatch.setattr(
        GreptimeDBClient,
        "_get_client",
        lambda self: httpx.Client(
            base_url=self.config.endpoint, transport=httpx.MockTransport(_handle)
        ),
    )
    listed = list_greptimedb_tables(**_CONFIG)
    masked_schema = listed["tables"][0]["schema"]
    assert masked_schema == "<HOSTNAME_0>" and real not in json.dumps(listed)

    # The model echoes the placeholder: the query must carry the original name.
    narrowed = list_greptimedb_tables(schema=masked_schema, **_CONFIG)
    assert narrowed["available"] is True and narrowed["count"] == 1, narrowed
    assert any(real in sql for sql in seen[1:]), seen[1:]
    assert masked_schema not in " ".join(seen[1:])

    # Same for a filter inside free-form SQL and for the logs `service` argument.
    query_greptimedb_sql(
        sql=f"SELECT * FROM information_schema.tables WHERE table_schema = '{masked_schema}'",
        **_CONFIG,
    )
    assert any(f"table_schema = '{real}'" in sql for sql in seen), seen[-1]
    query_greptimedb_logs(table="logs", service=masked_schema, **_CONFIG)
    assert any(f"\"service_name\" = '{real}'" in sql for sql in seen), seen[-1]


def test_logs_limit_above_the_default_is_honoured(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [
        [1795962501000000000 + i, f"line {i}", "INFO", "checkout", "", "host", 200]
        for i in range(120)
    ]

    def _handle(request: httpx.Request) -> httpx.Response:
        sql = parse_qs(request.content.decode())["sql"][0]
        if sql.startswith("DESCRIBE"):
            return httpx.Response(HTTPStatus.OK, json=_DESCRIBE_LOGS)
        return httpx.Response(
            HTTPStatus.OK,
            json={
                "output": [
                    {
                        "records": {
                            "schema": _LOG_ROWS["output"][0]["records"]["schema"],
                            "rows": rows,
                            "total_rows": len(rows),
                        }
                    }
                ]
            },
        )

    monkeypatch.setattr(
        GreptimeDBClient,
        "_get_client",
        lambda self: httpx.Client(
            base_url=self.config.endpoint, transport=httpx.MockTransport(_handle)
        ),
    )
    result = query_greptimedb_logs(table="logs", limit=100, **{**_CONFIG, "max_results": 200})
    assert result["available"] is True and result["effective_limit"] == 100
    assert len(result["logs"]) == 100, len(result["logs"])  # not cut to the old hard-coded 50
    assert result["truncated"] is True and "more than 100 logs match" in result["truncation_note"]
    # Exactly `limit` rows is a complete page, not a truncated one.
    rows[:] = rows[:40]
    exact = query_greptimedb_logs(table="logs", limit=40, **_CONFIG)
    assert len(exact["logs"]) == 40 and exact["truncated"] is False
    assert "truncation_note" not in exact


def test_logs_full_page_is_reported_as_incomplete_with_one_lookahead_row(
    fake_greptimedb: list[httpx.Request],
) -> None:
    result = query_greptimedb_logs(table="logs", limit=2, **_CONFIG)
    # The fixture serves three rows; two are kept and the page is known to be incomplete.
    assert (
        result["effective_limit"] == 2 and len(result["logs"]) == 2 and result["truncated"] is True
    )
    assert result["total"] == 3
    statement = parse_qs(fake_greptimedb[-1].content.decode())["sql"][0]
    assert statement.endswith("LIMIT 3")  # limit + 1
