"""Opt-in checks against a real GreptimeDB.

Set ``GREPTIMEDB_TEST_URL`` to run these read-only queries against that server,
plus ``GREPTIMEDB_TEST_DATABASE`` / ``GREPTIMEDB_TEST_USERNAME`` /
``GREPTIMEDB_TEST_PASSWORD`` when they differ from the defaults below (a server
with auth disabled ignores the credentials, but a connection always carries
them). Tables are discovered at session start, so the same suite runs against a
bare self-hosted server and against an OTLP-backed deployment; OTLP-specific
checks skip when ``opentelemetry_logs`` / ``opentelemetry_traces`` are absent.
Unset, the module is skipped so the default suite never depends on a live
database.
"""

from __future__ import annotations

import os
from typing import Any

import pytest

from integrations.greptimedb.client import GreptimeDBClient
from integrations.greptimedb.config import GreptimeDBConfig
from integrations.greptimedb.normalization import is_timestamp_type
from integrations.greptimedb.sql_builder import describe_records_to_columns
from integrations.probes import ProbeStatus

_LIVE_URL = os.getenv("GREPTIMEDB_TEST_URL", "").strip()

pytestmark = pytest.mark.skipif(not _LIVE_URL, reason="GREPTIMEDB_TEST_URL is not set")


def _live_config() -> GreptimeDBConfig:
    return GreptimeDBConfig(
        endpoint=_LIVE_URL,
        database=os.getenv("GREPTIMEDB_TEST_DATABASE", "public"),
        username=os.getenv("GREPTIMEDB_TEST_USERNAME", "greptime"),
        password=os.getenv("GREPTIMEDB_TEST_PASSWORD", "greptime"),
        timeout_seconds=30,
    )


def _live_params() -> dict[str, Any]:
    config = _live_config()
    return {
        "endpoint": config.endpoint,
        "database": config.database,
        "username": config.username,
        "password": config.password,
        "timeout_seconds": config.timeout_seconds,
    }


@pytest.fixture(scope="module")
def tables() -> dict[str, Any]:
    """Discovered facts about the live server: a timestamped table, a metric table, OTLP presence."""
    with GreptimeDBClient(_live_config()) as client:
        listed = client.sql(
            "SELECT table_name, table_type FROM information_schema.tables "
            "WHERE table_schema = 'public' ORDER BY table_name LIMIT 500"
        )
        assert listed["success"], listed
        names = [str(row[0]) for row in listed["rows"] if str(row[1]) == "BASE TABLE"]
        metric = next(
            (
                name
                for name in names
                if name.endswith(("_total", "_count", "_sum", "_bucket"))
                and not name.startswith("otelcol_")
            ),
            None,
        )
        timestamped: str | None = None
        for name in ("opentelemetry_traces", "opentelemetry_logs", metric or "", *names):
            if not name:
                continue
            described = client.sql(f'DESCRIBE "{name}"')
            if described["success"] and any(
                is_timestamp_type(column.data_type)
                for column in describe_records_to_columns(described["records"])
            ):
                timestamped = name
                break
    return {
        "names": names,
        "metric": metric,
        "timestamped": timestamped,
        "has_logs": "opentelemetry_logs" in names,
        "has_traces": "opentelemetry_traces" in names,
    }


def test_probe_and_select_one() -> None:
    with GreptimeDBClient(_live_config()) as client:
        probe = client.probe_access()
        assert probe.status is ProbeStatus.PASSED, probe.detail
        result = client.sql("SELECT version()")
    assert result["success"] is True, result
    version = result["records"][0]["version()"]
    assert version.count(".") >= 2, version


def test_show_databases_and_describe_round_trip(tables: dict[str, Any]) -> None:
    with GreptimeDBClient(_live_config()) as client:
        databases = client.sql("SHOW DATABASES")
        assert databases["success"] is True, databases
        assert "public" in {row[0] for row in databases["rows"]}
        described = client.sql(f'DESCRIBE "{tables["timestamped"]}"')
    assert described["success"] is True, described
    semantic_types = {record["Semantic Type"] for record in described["records"]}
    assert semantic_types & {"TAG", "TIMESTAMP", "FIELD"}, semantic_types


def test_timestamp_columns_are_typed_so_the_client_can_render_them(tables: dict[str, Any]) -> None:
    with GreptimeDBClient(_live_config()) as client:
        result = client.sql(f'SELECT * FROM "{tables["timestamped"]}" ORDER BY 1 DESC LIMIT 1')
    assert result["success"] is True, result
    assert any(is_timestamp_type(c["data_type"]) for c in result["column_schemas"])


@pytest.mark.skipif(not _LIVE_URL, reason="live only")
def test_promql_range_over_a_discovered_metric(tables: dict[str, Any]) -> None:
    if tables["metric"] is None:
        pytest.skip("no Prometheus-model metric table on this server")
    with GreptimeDBClient(_live_config()) as client:
        result = client.promql_range(f"count({tables['metric']})", minutes=30, step_seconds=300)
    assert result["success"] is True, result
    assert result["series_count"] >= 1, result
    values: list[list[Any]] = result["series"][0]["values"]
    assert values and all(isinstance(point[0], float) for point in values)


def test_errors_carry_the_server_code() -> None:
    with GreptimeDBClient(_live_config()) as client:
        result = client.sql("SELECT * FROM public.__opensre_missing_table__")
    assert result["success"] is False
    assert "code" in result and "missing" in result["error"].lower(), result


def test_tables_tool_lists_and_describes_live(tables: dict[str, Any]) -> None:
    from integrations.greptimedb.tools.list_greptimedb_tables_tool import list_greptimedb_tables

    listed = list_greptimedb_tables(schema="public", **_live_params())
    assert listed["available"] is True, listed
    assert "public" in listed["databases"] and listed["count"] >= 1, listed
    assert all(t["schema"] == "public" for t in listed["tables"])

    described = list_greptimedb_tables(table=f"public.{tables['timestamped']}", **_live_params())
    assert described["available"] is True and described["column_count"] >= 1, described
    assert any(c["semantic_type"] == "TIMESTAMP" for c in described["columns"]), described


def test_sql_tool_reads_live_and_refuses_writes(tables: dict[str, Any]) -> None:
    from integrations.greptimedb.tools.query_greptimedb_sql_tool import query_greptimedb_sql

    read = query_greptimedb_sql(
        f'SELECT count(*) AS n FROM "{tables["timestamped"]}"', **_live_params()
    )
    assert read["available"] is True and read["records"][0]["n"] >= 0, read
    assert read["sql"].endswith("LIMIT 101")

    refused = query_greptimedb_sql(f"DELETE FROM public.{tables['timestamped']}", **_live_params())
    assert refused["available"] is False and "only reads run here" in refused["error"], refused


def test_sql_tool_bounds_a_select_with_its_own_large_limit_live(tables: dict[str, Any]) -> None:
    from integrations.greptimedb.tools.query_greptimedb_sql_tool import query_greptimedb_sql

    read = query_greptimedb_sql(
        f'SELECT * FROM "{tables["timestamped"]}" LIMIT 5000',
        limit=5,
        **{**_live_params(), "max_results": 5},
    )
    assert read["available"] is True, read
    assert read["sql"] == (
        f'SELECT * FROM (SELECT * FROM "{tables["timestamped"]}" LIMIT 5000) AS bounded LIMIT 6'
    )
    assert read["row_count"] <= 5


def test_sql_tool_flags_a_capped_page_as_truncated_live(tables: dict[str, Any]) -> None:
    """Two matching rows, limit=1 → one row, truncated=True."""
    from integrations.greptimedb.tools.query_greptimedb_sql_tool import query_greptimedb_sql

    capped = query_greptimedb_sql(
        f'SELECT * FROM "{tables["timestamped"]}" ORDER BY 1 DESC',
        limit=1,
        **{**_live_params(), "max_results": 1},
    )
    assert capped["available"] is True, capped
    assert capped["row_count"] == 1 and len(capped["records"]) == 1
    assert capped["truncated"] is True and capped["truncation_exact"] is True
    assert "more than 1 rows match" in capped["truncation_note"]
    assert capped["sql"].endswith("AS bounded LIMIT 2")


def test_metrics_tool_end_to_end(tables: dict[str, Any]) -> None:
    from integrations.greptimedb.tools.query_greptimedb_metrics_tool import query_greptimedb_metrics

    if tables["metric"] is None:
        pytest.skip("no Prometheus-model metric table on this server")
    result = query_greptimedb_metrics(
        f"count({tables['metric']})",
        time_range_minutes=30,
        step_seconds=300,
        **_live_params(),
    )
    assert result["available"] is True, result
    assert result["series_count"] >= 1 and result["summary"][0]["last"] >= 1, result


def test_logs_tool_explains_a_missing_table_from_the_server() -> None:
    from integrations.greptimedb.tools.query_greptimedb_logs_tool import query_greptimedb_logs

    result = query_greptimedb_logs(table="public.__opensre_missing_log_table__", **_live_params())
    assert result["available"] is False
    assert "Table not found" in result["error"], result


# --- OTLP deployment (the OpenTelemetry demo) -------------------------------------


def test_otlp_logs_are_filtered_by_service_from_resource_attributes(tables: dict[str, Any]) -> None:
    if not tables["has_logs"]:
        pytest.skip("no opentelemetry_logs table")
    from integrations.greptimedb.tools.query_greptimedb_logs_tool import query_greptimedb_logs

    result = query_greptimedb_logs(time_range_minutes=60, limit=3, **_live_params())
    assert result["available"] is True, result
    assert result["columns"]["service_json"] == "resource_attributes"
    if result["total"]:
        assert result["logs"][0]["service"], result["logs"][0]
        assert result["logs"][0]["timestamp"][:2] == "20"
        service = result["logs"][0]["service"]
        scoped = query_greptimedb_logs(
            service=service, time_range_minutes=60, limit=3, **_live_params()
        )
        assert scoped["available"] is True and scoped["total"] >= 1, scoped
        assert all(log["service"] == service for log in scoped["logs"])


def test_otlp_traces_group_by_trace_with_real_roots(tables: dict[str, Any]) -> None:
    if not tables["has_traces"]:
        pytest.skip("no opentelemetry_traces table")
    from integrations.greptimedb.tools.query_greptimedb_traces_tool import query_greptimedb_traces

    result = query_greptimedb_traces(time_range_minutes=30, limit=30, **_live_params())
    assert result["available"] is True and result["trace_count"] >= 1, result
    trace = result["traces"][0]
    assert trace["trace_id"] and trace["span_count"] >= 1
    assert (
        trace["start"][:2] == "20"
        and trace["duration_ms"] is None
        or isinstance(trace["duration_ms"], float)
    )
    # Roots are identified by a NULL parent id on this table.
    assert all(span["parent_known"] for span in trace["spans"])
