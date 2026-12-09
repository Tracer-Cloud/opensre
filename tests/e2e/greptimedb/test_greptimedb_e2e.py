"""Live end-to-end tests for the GreptimeDB integration (see tests/e2e/AGENTS.md).

Real server, no mocks. The suite drives the path the agent takes — environment
credentials → catalog classification → ``availability_view`` → registered tool
``extract_params``/``run`` — so it proves the integration works as the agent uses
it, not just the client. Against the seeded local stack
(``make greptimedb-local-up greptimedb-local-seed``, ``GREPTIMEDB_LOCAL_STACK=1``)
the seeded trace and services are asserted exactly; against any other
GreptimeDB the assertions are shape-based and OTLP-specific checks skip when the
OTLP tables are absent.
"""

from __future__ import annotations

from typing import Any

import pytest

from core.tool import SideEffectLevel
from core.tool.execution import availability_view
from integrations._catalog_impl import classify_integrations, load_env_integrations
from integrations.greptimedb.local_stack.seed import (
    ERROR_MESSAGE,
    ERROR_TRACE_ID,
    INFO_SERVICES,
    SERVICE,
)
from integrations.verify import verify_integrations
from tests.e2e.greptimedb.env_requirements import GreptimeDBTarget, require_greptimedb_env
from tools.registry import get_registered_tool, get_registered_tools, integration_of_tool

pytestmark = pytest.mark.e2e

_ALL_TOOLS = (
    "query_greptimedb_logs",
    "query_greptimedb_metrics",
    "query_greptimedb_traces",
    "list_greptimedb_tables",
    "query_greptimedb_sql",
)


@pytest.fixture(scope="session")
def target() -> GreptimeDBTarget:
    return require_greptimedb_env()


@pytest.fixture(scope="session")
def view(target: GreptimeDBTarget) -> dict[str, Any]:
    """The availability view the harness would hand the registry for this environment."""
    return availability_view(classify_integrations(load_env_integrations()))


def _run(view: dict[str, Any], name: str, **over: Any) -> dict[str, Any]:
    tool = get_registered_tool(name)
    assert tool is not None, name
    result: dict[str, Any] = tool.run(**{**tool.extract_params(view), **over})
    return result


def test_verify_reports_passed(target: GreptimeDBTarget) -> None:
    rows = verify_integrations("greptimedb")
    assert rows and rows[0]["status"] == "passed", rows


def test_every_greptimedb_tool_is_reachable_from_classified_credentials(
    view: dict[str, Any],
) -> None:
    registered = {
        t.name for t in get_registered_tools() if integration_of_tool(t.name) == "greptimedb"
    }
    assert set(_ALL_TOOLS) <= registered
    for name in _ALL_TOOLS:
        tool = get_registered_tool(name)
        assert tool is not None and tool.is_available(view) is True, name
        assert tool.side_effect_level == SideEffectLevel.READ_ONLY, name
        assert tool.concurrency_safe is True, name


def test_tables_discovery_and_describe(view: dict[str, Any]) -> None:
    listed = _run(view, "list_greptimedb_tables", schema="public", limit=50)
    assert listed["available"] is True, listed
    assert listed["count"] >= 1 and all(t["schema"] == "public" for t in listed["tables"])
    described = _run(view, "list_greptimedb_tables", table=f"public.{listed['tables'][0]['name']}")
    assert described["available"] is True and described["column_count"] >= 1, described


def test_logs_filters_by_severity_and_service(
    view: dict[str, Any], target: GreptimeDBTarget
) -> None:
    errors = _run(view, "query_greptimedb_logs", severity="error", time_range_minutes=60, limit=20)
    assert errors["available"] is True, errors
    assert all(
        log["severity"] in {"ERROR", "ERR", "FATAL", "CRITICAL", "CRIT"} for log in errors["logs"]
    )
    if target.seeded:
        assert errors["total"] == 3 and errors["truncated"] is False
        assert {log["service"] for log in errors["logs"]} == {"frontend", SERVICE, "payment"}
        payment = _run(
            view, "query_greptimedb_logs", service="payment", time_range_minutes=60, limit=20
        )
        assert payment["total"] == 1 and payment["logs"][0]["message"] == ERROR_MESSAGE
        assert payment["logs"][0]["trace_id"] == ERROR_TRACE_ID
        assert payment["logs"][0]["service"] == "payment"  # resolved from resource attributes
        for service in INFO_SERVICES:
            info = _run(
                view, "query_greptimedb_logs", service=service, time_range_minutes=60, limit=20
            )
            assert info["total"] >= 1 and all(log["service"] == service for log in info["logs"]), (
                service
            )
    else:
        # Any OTLP log table: the service filter must never widen to other services.
        if errors["logs"] and errors["columns"].get("service_json"):
            service = errors["logs"][0]["service"]
            scoped = _run(
                view, "query_greptimedb_logs", service=service, time_range_minutes=60, limit=20
            )
            assert scoped["total"] >= 1 and all(log["service"] == service for log in scoped["logs"])


def test_traces_group_by_trace_with_root_and_error(
    view: dict[str, Any], target: GreptimeDBTarget
) -> None:
    if target.seeded:
        by_id = _run(
            view,
            "query_greptimedb_traces",
            trace_id=ERROR_TRACE_ID,
            time_range_minutes=60,
            limit=20,
        )
        assert by_id["available"] is True and by_id["trace_count"] == 1, by_id
        trace = by_id["traces"][0]
        assert trace["root_observed"] is True
        assert trace["root_span"] == "POST /checkout" and trace["service"] == "frontend"
        assert trace["span_count"] == 3 and trace["error"] is True
        assert trace["duration_ms"] == 230.0
        assert [s["parent_known"] for s in trace["spans"]] == [True, True, True]
        # A service filter returns only that service's spans: the root is not among them.
        payment = _run(
            view, "query_greptimedb_traces", service="payment", time_range_minutes=60, limit=20
        )
        assert payment["trace_count"] == 1 and payment["traces"][0]["root_observed"] is False
        assert payment["traces"][0]["error"] is True
        return
    recent = _run(view, "query_greptimedb_traces", time_range_minutes=60, limit=20)
    assert recent["available"] is True, recent
    for trace in recent["traces"]:
        assert trace["trace_id"] and trace["span_count"] >= 1
        assert trace["root_observed"] == (trace["root_span"] is not None)
        assert all(span["parent_known"] for span in trace["spans"])


def test_metrics_range_query(view: dict[str, Any]) -> None:
    listed = _run(view, "list_greptimedb_tables", schema="public", limit=500)
    names = [t["name"] for t in listed.get("tables", [])]
    metric = next((n for n in names if n.endswith(("_total", "_count", "_sum", "_bucket"))), None)
    if metric is None:
        pytest.skip("no Prometheus-model metric table on this server")
    result = _run(
        view,
        "query_greptimedb_metrics",
        query=f"count({metric})",
        time_range_minutes=30,
        step_seconds=300,
    )
    assert result["available"] is True and result["series_count"] >= 1, result
    assert result["summary"][0]["last"] >= 1


def test_sql_is_read_only_and_bounded(view: dict[str, Any], target: GreptimeDBTarget) -> None:
    table = (
        "opentelemetry_traces"
        if target.seeded
        else _run(view, "list_greptimedb_tables", schema="public")["tables"][0]["name"]
    )
    read = _run(view, "query_greptimedb_sql", sql=f"SELECT count(*) AS n FROM {table}", limit=5)
    assert read["available"] is True and read["records"][0]["n"] >= 0, read
    assert read["sql"].endswith("LIMIT 6")  # limit + one lookahead row
    refused = _run(view, "query_greptimedb_sql", sql=f"DELETE FROM {table}")
    assert refused["available"] is False and "only reads run here" in refused["error"]


def test_named_instances_route_and_unknown_names_are_refused(
    view: dict[str, Any], target: GreptimeDBTarget
) -> None:
    import os

    # Two named instances pointing at the same server: routing is observable by the echoed name.
    os.environ["GREPTIMEDB_INSTANCES"] = (
        f'[{{"name":"e2e-a","endpoint":"{target.url}","database":"{target.database}",'
        f'"username":"{target.username}","password":"{target.password}"}},'
        f'{{"name":"e2e-b","endpoint":"{target.url}","database":"{target.database}",'
        f'"username":"{target.username}","password":"{target.password}"}}]'
    )
    try:
        two = availability_view(classify_integrations(load_env_integrations()))
        second = _run(two, "query_greptimedb_sql", sql="SELECT 1", instance="e2e-b")
        assert second["available"] is True and second["instance"] == "e2e-b", second
        unknown = _run(two, "query_greptimedb_sql", sql="SELECT 1", instance="nope")
        assert unknown["available"] is False and "e2e-a, e2e-b" in unknown["error"]
    finally:
        os.environ.pop("GREPTIMEDB_INSTANCES", None)
