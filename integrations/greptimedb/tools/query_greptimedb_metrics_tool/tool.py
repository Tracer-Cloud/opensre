"""GreptimeDB metrics tool — a PromQL range query normalized into series plus a per-series summary.

The client speaks either PromQL transport (0.x Prometheus routes or the 1.x
``/v1/promql`` columnar form); this tool only sees normalized series, so the
agent gets the same shape regardless of the server's release.
"""

from __future__ import annotations

from typing import Any, cast

from core.domain.types.evidence import record_evidence_entry
from core.tool import SideEffectLevel
from core.tool_framework import tool
from infrastructure.text.truncation import truncate
from integrations.greptimedb.availability import greptimedb_available_or_backend
from integrations.greptimedb.client import DEFAULT_PROMQL_STEP_SECONDS, GreptimeDBClient
from integrations.greptimedb.config import (
    DEFAULT_GREPTIMEDB_MAX_RESULTS,
    DEFAULT_GREPTIMEDB_TIMEOUT_SECONDS,
    GreptimeDBConfig,
    clamp_limit,
    greptimedb_extract_params,
)
from integrations.greptimedb.output_masking import mask_tool_output, masked_tool_unavailable

SOURCE = "greptimedb_metrics"
EVIDENCE_LABEL = "GreptimeDB Metrics"
DEFAULT_LIMIT = 100
_QUERY_TRUNCATE_LEN = 120
_NOT_CONFIGURED = (
    "GreptimeDB is not configured. Run `opensre integrations setup greptimedb` "
    "or set GREPTIMEDB_URL."
)


def _metrics_extract_params(sources: dict[str, dict]) -> dict[str, Any]:
    gd = sources.get("greptimedb", {})
    return {
        **greptimedb_extract_params(sources),
        "time_range_minutes": gd.get("time_range_minutes", 60),
        "step_seconds": DEFAULT_PROMQL_STEP_SECONDS,
        "limit": DEFAULT_LIMIT,
        "greptimedb_backend": gd.get("_greptimedb_metrics_backend"),
    }


def _as_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return None
    return None


def _series_summary(series: dict[str, Any]) -> dict[str, Any]:
    """``last/min/max`` per series so the agent can read a trend without scanning points."""
    numbers = [
        point
        for point in (_as_float(value) for _, value in series.get("values", []))
        if point is not None
    ]
    labels = dict(series.get("metric") or {})
    name = str(labels.pop("__name__", "") or "")
    summary: dict[str, Any] = {"labels": labels, "points": len(series.get("values", []))}
    if name:
        summary["name"] = name
    if numbers:
        summary["last"] = numbers[-1]
        summary["min"] = min(numbers)
        summary["max"] = max(numbers)
    return summary


def _normalize_metrics(
    result: dict[str, Any],
    *,
    query: str,
    time_range_minutes: int,
    step_seconds: int,
    limit: int,
    max_results: int,
) -> dict[str, Any]:
    if not result.get("success"):
        return masked_tool_unavailable(
            SOURCE, str(result.get("error") or "PromQL query failed"), series=[]
        )
    all_series = [series for series in result.get("series", []) if isinstance(series, dict)]
    truncated_series = len(all_series) > max_results
    series = all_series[:max_results]
    point_limit = max(int(limit), 1)
    truncated_points = False
    for item in series:
        values = item.get("values") or []
        if len(values) > point_limit:
            item["values"] = values[-point_limit:]
            truncated_points = True
    output: dict[str, Any] = {
        "source": SOURCE,
        "available": True,
        "query": query,
        "time_range_minutes": time_range_minutes,
        "step_seconds": step_seconds,
        "result_type": result.get("result_type", "matrix"),
        "series_count": len(series),
        "point_count": sum(len(item.get("values", [])) for item in series),
        "series": series,
        "summary": [_series_summary(item) for item in series],
    }
    if not series:
        output["message"] = (
            "The query matched no series in the window; check the metric name and labels."
        )
    notes = []
    if truncated_series:
        notes.append(f"series truncated to {max_results} of {len(all_series)}")
    if truncated_points:
        notes.append(f"points per series truncated to the most recent {point_limit}")
    if notes:
        output["truncation_note"] = "; ".join(notes)
    return cast(dict[str, Any], mask_tool_output(output))


def _map_query_greptimedb_metrics(
    evidence: dict[str, Any], output: dict[str, Any], _tool_input: dict[str, Any]
) -> None:
    """Cite how many series a PromQL query returned and what it asked for."""
    if not output.get("available"):
        return
    count = int(output.get("series_count", 0) or 0)
    if not count:
        return
    evidence["greptimedb_metric_results"] = output
    record_evidence_entry(
        evidence,
        source="query_greptimedb_metrics",
        label=EVIDENCE_LABEL,
        summary=f"{count} series for {truncate(str(output.get('query', '')), _QUERY_TRUNCATE_LEN)}",
    )


_METRICS_ANTI_EXAMPLES = (
    "Do not pass log filters here — this runs PromQL; use query_greptimedb_logs for log lines.",
    "Do not guess metric names; `SHOW TABLES FROM public` via query_greptimedb_sql lists the metric tables.",
    "Do not request a step finer than the window needs; a 60s step over hours is usually enough.",
)


@tool(
    name="query_greptimedb_metrics",
    display_name="GreptimeDB metrics",
    source="greptimedb",
    side_effect_level=SideEffectLevel.READ_ONLY,
    concurrency_safe=True,
    tags=("metrics", "observability"),
    description=(
        "Run a PromQL range query against GreptimeDB over a time window; returns each matching "
        "series with its points plus a per-series last/min/max summary."
    ),
    use_cases=[
        "Checking CPU, memory, or request-rate trends for a service around an incident",
        "Comparing error-rate metrics before and after a deploy",
        "Reading the current value of a metric for one instance",
    ],
    anti_examples=list(_METRICS_ANTI_EXAMPLES),
    requires=["query"],
    input_schema={
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "PromQL expression, e.g. rate(http_requests_total[5m])",
            },
            "time_range_minutes": {"type": "integer", "default": 60},
            "step_seconds": {"type": "integer", "default": DEFAULT_PROMQL_STEP_SECONDS},
            "limit": {
                "type": "integer",
                "default": DEFAULT_LIMIT,
                "description": "Most recent points kept per series",
            },
        },
        "required": ["query"],
    },
    injected_params=("endpoint", "database", "timeout_seconds", "max_results"),
    is_available=greptimedb_available_or_backend,
    extract_params=_metrics_extract_params,
    evidence_mapper=_map_query_greptimedb_metrics,
)
def query_greptimedb_metrics(
    query: str = "",
    time_range_minutes: int = 60,
    step_seconds: int = DEFAULT_PROMQL_STEP_SECONDS,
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
    """Run a PromQL range query against GreptimeDB over a time window."""
    expression = (query or "").strip()
    if not expression:
        return masked_tool_unavailable(SOURCE, "A PromQL `query` is required.", series=[])
    if greptimedb_backend is not None:
        result = cast(
            "dict[str, Any]",
            greptimedb_backend.query_metrics(
                query=expression, time_range_minutes=time_range_minutes, step_seconds=step_seconds
            ),
        )
        return _normalize_metrics(
            result,
            query=expression,
            time_range_minutes=time_range_minutes,
            step_seconds=step_seconds,
            limit=limit,
            max_results=max_results,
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
        return masked_tool_unavailable(SOURCE, conflict or _NOT_CONFIGURED, series=[])
    with GreptimeDBClient(config) as client:
        result = client.promql_range(
            expression, minutes=time_range_minutes, step_seconds=step_seconds
        )
    return _normalize_metrics(
        result,
        query=expression,
        time_range_minutes=time_range_minutes,
        step_seconds=step_seconds,
        limit=clamp_limit(limit, config.max_results),
        max_results=config.max_results,
    )


__all__ = ["EVIDENCE_LABEL", "SOURCE", "query_greptimedb_metrics"]
