"""Opt-in checks against a real GreptimeDB.

Set ``GREPTIMEDB_TEST_URL`` to run these read-only queries against that server,
plus ``GREPTIMEDB_TEST_DATABASE`` / ``GREPTIMEDB_TEST_USERNAME`` /
``GREPTIMEDB_TEST_PASSWORD`` when it differs from the defaults below (a server
with auth disabled ignores the credentials, but a connection always carries
them). Unset, the module is skipped so the default suite never depends on a
live database.
"""

from __future__ import annotations

import os
from typing import Any

import pytest

from integrations.greptimedb.client import GreptimeDBClient
from integrations.greptimedb.config import GreptimeDBConfig
from integrations.greptimedb.normalization import is_timestamp_type
from integrations.probes import ProbeStatus

_LIVE_URL = os.getenv("GREPTIMEDB_TEST_URL", "").strip()

pytestmark = pytest.mark.skipif(not _LIVE_URL, reason="GREPTIMEDB_TEST_URL is not set")


def _live_config() -> GreptimeDBConfig:
    return GreptimeDBConfig(
        endpoint=_LIVE_URL,
        database=os.getenv("GREPTIMEDB_TEST_DATABASE", "public"),
        username=os.getenv("GREPTIMEDB_TEST_USERNAME", "greptime"),
        password=os.getenv("GREPTIMEDB_TEST_PASSWORD", "greptime"),
        timeout_seconds=15,
    )


def test_probe_and_select_one() -> None:
    with GreptimeDBClient(_live_config()) as client:
        probe = client.probe_access()
        assert probe.status is ProbeStatus.PASSED, probe.detail
        result = client.sql("SELECT version()")
    assert result["success"] is True, result
    version = result["records"][0]["version()"]
    assert version.count(".") >= 2, version


def test_show_databases_and_describe_round_trip() -> None:
    with GreptimeDBClient(_live_config()) as client:
        databases = client.sql("SHOW DATABASES")
        assert databases["success"] is True, databases
        names = {row[0] for row in databases["rows"]}
        assert "public" in names, names

        described = client.sql("DESCRIBE public.greptime_app_version")
    assert described["success"] is True, described
    semantic_types = {record["Semantic Type"] for record in described["records"]}
    assert semantic_types & {"TAG", "TIMESTAMP", "FIELD"}, semantic_types


def test_metric_table_timestamps_are_normalized_by_data_type() -> None:
    with GreptimeDBClient(_live_config()) as client:
        result = client.sql(
            "SELECT greptime_timestamp, greptime_value FROM public.greptime_app_version "
            "ORDER BY greptime_timestamp DESC LIMIT 1"
        )
    assert result["success"] is True, result
    timestamp_column = result["column_schemas"][0]
    assert is_timestamp_type(timestamp_column["data_type"])
    assert isinstance(result["rows"][0][0], int), result["rows"][0]


def test_promql_range_over_a_self_monitoring_metric() -> None:
    with GreptimeDBClient(_live_config()) as client:
        result = client.promql_range(
            "count(greptime_cpu_limit_in_millicores)", minutes=10, step_seconds=60
        )
    assert result["success"] is True, result
    assert result["series_count"] >= 1, result
    values: list[list[Any]] = result["series"][0]["values"]
    assert values and all(isinstance(point[0], float) for point in values)


def test_errors_carry_the_server_code() -> None:
    with GreptimeDBClient(_live_config()) as client:
        result = client.sql("SELECT * FROM public.__opensre_missing_table__")
    assert result["success"] is False
    assert "code" in result and "missing" in result["error"].lower(), result


def test_metrics_tool_end_to_end() -> None:
    from integrations.greptimedb.tools.query_greptimedb_metrics_tool import query_greptimedb_metrics

    config = _live_config()
    result = query_greptimedb_metrics(
        "count(greptime_cpu_limit_in_millicores)",
        time_range_minutes=10,
        step_seconds=60,
        endpoint=config.endpoint,
        database=config.database,
        username=config.username,
        password=config.password,
        timeout_seconds=config.timeout_seconds,
    )
    assert result["available"] is True, result
    assert result["series_count"] >= 1 and result["summary"][0]["last"] >= 1, result


def test_logs_tool_explains_a_missing_table_from_the_server() -> None:
    from integrations.greptimedb.tools.query_greptimedb_logs_tool import query_greptimedb_logs

    config = _live_config()
    result = query_greptimedb_logs(
        table="public.__opensre_missing_log_table__",
        endpoint=config.endpoint,
        database=config.database,
        username=config.username,
        password=config.password,
        timeout_seconds=config.timeout_seconds,
    )
    assert result["available"] is False
    assert "Table not found" in result["error"], result


def _live_params() -> dict[str, Any]:
    config = _live_config()
    return {
        "endpoint": config.endpoint,
        "database": config.database,
        "username": config.username,
        "password": config.password,
        "timeout_seconds": config.timeout_seconds,
    }


def test_tables_tool_lists_and_describes_live() -> None:
    from integrations.greptimedb.tools.list_greptimedb_tables_tool import list_greptimedb_tables

    listed = list_greptimedb_tables(**_live_params())
    assert listed["available"] is True, listed
    assert "public" in listed["databases"] and listed["count"] >= 1, listed
    assert all(
        t["schema"] not in ("information_schema", "greptime_private") for t in listed["tables"]
    )

    described = list_greptimedb_tables(table="public.greptime_app_version", **_live_params())
    assert described["available"] is True and described["column_count"] >= 1, described
    assert any(c["semantic_type"] == "TIMESTAMP" for c in described["columns"]), described


def test_sql_tool_reads_live_and_refuses_writes() -> None:
    from integrations.greptimedb.tools.query_greptimedb_sql_tool import query_greptimedb_sql

    read = query_greptimedb_sql(
        "SELECT count(*) AS n FROM public.greptime_app_version", **_live_params()
    )
    assert read["available"] is True and read["records"][0]["n"] >= 1, read
    assert read["sql"].endswith("LIMIT 101")

    refused = query_greptimedb_sql("DELETE FROM public.greptime_app_version", **_live_params())
    assert refused["available"] is False and "only reads run here" in refused["error"], refused


def test_sql_tool_bounds_a_select_with_its_own_large_limit_live() -> None:
    from integrations.greptimedb.tools.query_greptimedb_sql_tool import query_greptimedb_sql

    read = query_greptimedb_sql(
        "SELECT greptime_value FROM public.greptime_app_version LIMIT 5000",
        limit=5,
        **{**_live_params(), "max_results": 5},
    )
    assert read["available"] is True, read
    assert read["sql"] == (
        "SELECT * FROM (SELECT greptime_value FROM public.greptime_app_version LIMIT 5000) AS bounded LIMIT 6"
    )
    assert read["row_count"] <= 5


def test_sql_tool_flags_a_capped_page_as_truncated_live() -> None:
    """The reviewer's scenario: two matching rows, limit=1 → one row, truncated=True."""
    from integrations.greptimedb.tools.query_greptimedb_sql_tool import query_greptimedb_sql

    capped = query_greptimedb_sql(
        "SELECT greptime_value FROM public.greptime_app_version ORDER BY greptime_timestamp DESC",
        limit=1,
        **{**_live_params(), "max_results": 1},
    )
    assert capped["available"] is True, capped
    assert capped["row_count"] == 1 and len(capped["records"]) == 1
    assert capped["truncated"] is True and capped["truncation_exact"] is True
    assert "more than 1 rows match" in capped["truncation_note"]
    assert capped["sql"].endswith("AS bounded LIMIT 2")
