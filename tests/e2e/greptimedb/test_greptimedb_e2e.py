"""Exercise the registered GreptimeDB tools against a seeded local server."""

from __future__ import annotations

import json
from typing import Any

import pytest

from config.constants import (
    DEFAULT_GREPTIMEDB_LOGS_TABLE,
    DEFAULT_GREPTIMEDB_TRACES_TABLE,
    GREPTIMEDB_DATABASE_ENV,
    GREPTIMEDB_INSTANCES_ENV,
    GREPTIMEDB_LOGS_TABLE_ENV,
    GREPTIMEDB_MAX_RESULTS_ENV,
    GREPTIMEDB_PASSWORD_ENV,
    GREPTIMEDB_TIMEOUT_SECONDS_ENV,
    GREPTIMEDB_TRACES_TABLE_ENV,
    GREPTIMEDB_URL_ENV,
    GREPTIMEDB_USERNAME_ENV,
)
from core.tool.execution import availability_view
from integrations.catalog import classify_integrations, load_env_integrations
from integrations.greptimedb.verifier import verify_greptimedb
from tests.e2e.greptimedb.seed import (
    ERROR_MESSAGE,
    ERROR_TRACE_ID,
    METRIC_NAME,
    METRIC_VALUE,
    PLACEHOLDER_PASSWORD,
    PLACEHOLDER_USERNAME,
    SERVICE,
)
from tools.registry import get_registered_tool

pytestmark = pytest.mark.e2e


@pytest.fixture
def local_config(endpoint: str, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    config = {
        "endpoint": endpoint,
        "database": "public",
        "username": PLACEHOLDER_USERNAME,
        "password": PLACEHOLDER_PASSWORD,
    }
    for name, value in {
        GREPTIMEDB_URL_ENV: config["endpoint"],
        GREPTIMEDB_DATABASE_ENV: config["database"],
        GREPTIMEDB_USERNAME_ENV: config["username"],
        GREPTIMEDB_PASSWORD_ENV: config["password"],
        GREPTIMEDB_INSTANCES_ENV: "",
        GREPTIMEDB_TIMEOUT_SECONDS_ENV: "10",
        GREPTIMEDB_MAX_RESULTS_ENV: "100",
        GREPTIMEDB_LOGS_TABLE_ENV: DEFAULT_GREPTIMEDB_LOGS_TABLE,
        GREPTIMEDB_TRACES_TABLE_ENV: DEFAULT_GREPTIMEDB_TRACES_TABLE,
    }.items():
        monkeypatch.setenv(name, value)
    return config


def _greptimedb_view() -> dict[str, Any]:
    records = [record for record in load_env_integrations() if record["service"] == "greptimedb"]
    return availability_view(classify_integrations(records))


@pytest.fixture
def view(local_config: dict[str, str]) -> dict[str, Any]:
    return _greptimedb_view()


def _run(view: dict[str, Any], name: str, **params: Any) -> dict[str, Any]:
    tool = get_registered_tool(name)
    assert tool is not None and tool.is_available(view), name
    result: dict[str, Any] = tool.run(**{**tool.extract_params(view), **params})
    return result


def test_verify_reports_passed(local_config: dict[str, str]) -> None:
    result = verify_greptimedb("env", dict(local_config))
    assert result["status"] == "passed", result


def test_tables_discovery_and_describe(view: dict[str, Any]) -> None:
    listed = _run(view, "list_greptimedb_tables", schema="public")
    assert listed["available"] is True, listed
    assert {DEFAULT_GREPTIMEDB_LOGS_TABLE, DEFAULT_GREPTIMEDB_TRACES_TABLE, METRIC_NAME} <= {
        table["name"] for table in listed["tables"] if table["schema"] == "public"
    }
    described = _run(
        view, "list_greptimedb_tables", table=f"public.{DEFAULT_GREPTIMEDB_TRACES_TABLE}"
    )
    assert described["available"] is True and described["column_count"] >= 1, described


def test_logs_filter_by_severity_and_resource_service(view: dict[str, Any]) -> None:
    errors = _run(view, "query_greptimedb_logs", severity="error", limit=20)
    assert errors["available"] is True, errors
    assert errors["total"] == 3 and errors["truncated"] is False
    assert {log["severity"] for log in errors["logs"]} == {"ERROR"}
    assert {log["service"] for log in errors["logs"]} == {"frontend", SERVICE, "payment"}

    payment = _run(view, "query_greptimedb_logs", service="payment", limit=20)
    assert payment["available"] is True and payment["total"] == 1, payment
    log = payment["logs"][0]
    assert (log["service"], log["message"], log["trace_id"]) == (
        "payment",
        ERROR_MESSAGE,
        ERROR_TRACE_ID,
    )


def test_traces_group_spans_and_identify_observed_root(view: dict[str, Any]) -> None:
    by_id = _run(view, "query_greptimedb_traces", trace_id=ERROR_TRACE_ID, limit=20)
    assert by_id["available"] is True and by_id["trace_count"] == 1, by_id
    trace = by_id["traces"][0]
    assert trace["root_observed"] is True
    assert (trace["root_span"], trace["service"]) == ("POST /checkout", "frontend")
    assert trace["span_count"] == 3 and trace["error"] is True
    assert trace["duration_ms"] == 230.0
    assert all(span["parent_known"] for span in trace["spans"])

    payment = _run(view, "query_greptimedb_traces", service="payment", limit=20)
    assert payment["available"] is True and payment["trace_count"] == 1, payment
    assert payment["traces"][0]["root_observed"] is False
    assert payment["traces"][0]["error"] is True


def test_metrics_range_query(view: dict[str, Any]) -> None:
    result = _run(
        view,
        "query_greptimedb_metrics",
        query=f'{METRIC_NAME}{{service="{SERVICE}"}}',
        time_range_minutes=60,
        step_seconds=60,
    )
    assert result["available"] is True and result["series_count"] == 1, result
    assert result["summary"][0]["last"] == METRIC_VALUE


def test_sql_is_read_only_and_bounded(view: dict[str, Any]) -> None:
    table = DEFAULT_GREPTIMEDB_TRACES_TABLE
    read = _run(view, "query_greptimedb_sql", sql=f"SELECT count(*) AS n FROM {table}", limit=5)
    assert read["available"] is True and read["records"] == [{"n": 3}], read
    assert read["sql"].endswith("LIMIT 6")
    refused = _run(view, "query_greptimedb_sql", sql=f"DELETE FROM {table} WHERE 1 = 0")
    assert refused["available"] is False and "only reads run here" in refused["error"]


def test_named_instances_route_and_unknown_names_are_refused(
    local_config: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(
        GREPTIMEDB_INSTANCES_ENV,
        json.dumps([{"name": name, **local_config} for name in ("e2e-a", "e2e-b")]),
    )
    instances = _greptimedb_view()
    second = _run(instances, "query_greptimedb_sql", sql="SELECT 1", instance="e2e-b")
    assert second["available"] is True and second["instance"] == "e2e-b", second
    unknown = _run(instances, "query_greptimedb_sql", sql="SELECT 1", instance="nope")
    assert unknown["available"] is False and "e2e-a, e2e-b" in unknown["error"]
