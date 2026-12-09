"""Normalize GreptimeDB responses into the shapes tools return.

Two wire formats exist and a client may meet either:

- SQL ``POST /v1/sql`` on 0.x wraps rows as ``output[0].records`` (a list)
  beside ``output[0].schema``; 1.x wraps them as ``output[0].records`` — an
  object holding ``schema``, ``rows`` and ``total_rows``.
- PromQL is served on 0.x by the Prometheus-style routes (``/v1/promql``,
  ``/v1/promql/range``) returning ``{status, data:{result}}``; 1.x serves only
  ``GET /v1/promql?query&start&end&step`` and answers with the SQL columnar
  shape.

Everything here is pure: no I/O, no configuration, so the parsing is tested
against recorded payloads.
"""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime
from typing import Any

#: ``data_type`` prefix GreptimeDB uses for every timestamp column.
_TIMESTAMP_TYPE_PREFIX = "Timestamp"
_TIMESTAMP_DIVISORS = {
    "TimestampNanosecond": 1_000_000_000,
    "TimestampMicrosecond": 1_000_000,
    "TimestampMillisecond": 1_000,
    "TimestampSecond": 1,
}
_NUMERIC_TYPE_PREFIXES = ("Float", "Int", "UInt", "Decimal")
_ERROR_BODY_CHARS = 200


def column_schemas_from_sql_payload(payload: Any) -> list[dict[str, str]]:
    """``[{"name", "data_type"}]`` for the first result set, from either SQL shape."""
    if not isinstance(payload, dict):
        return []
    outputs = payload.get("output")
    if not isinstance(outputs, list) or not outputs or not isinstance(outputs[0], dict):
        return []
    first = outputs[0]
    records = first.get("records")
    schema = records.get("schema") if isinstance(records, dict) else first.get("schema")
    column_schemas = schema.get("column_schemas") if isinstance(schema, dict) else None
    return [
        {"name": str(column.get("name", "")), "data_type": str(column.get("data_type", ""))}
        for column in (column_schemas or [])
        if isinstance(column, dict)
    ]


def rows_from_sql_payload(payload: Any) -> list[list[Any]]:
    """Rows of the first result set, from either SQL shape."""
    if not isinstance(payload, dict):
        return []
    outputs = payload.get("output")
    if not isinstance(outputs, list) or not outputs or not isinstance(outputs[0], dict):
        return []
    records = outputs[0].get("records")
    raw_rows = records.get("rows") if isinstance(records, dict) else records
    if not isinstance(raw_rows, list):
        return []
    return [list(row) for row in raw_rows if isinstance(row, (list, tuple))]


def records_from_sql_payload(payload: Any) -> tuple[list[str], list[list[Any]]]:
    """Column names and rows — the pre-1.x convenience view of the two helpers above."""
    names = [column["name"] for column in column_schemas_from_sql_payload(payload)]
    return names, rows_from_sql_payload(payload)


def has_record_set(payload: Any) -> bool:
    """Whether a 200 body carries one of the two record-set shapes (or an empty ``output`` list).

    0.x wraps rows as ``output[0].records`` beside ``output[0].schema``; 1.x as
    ``output[0].records = {schema, rows, total_rows}``. Anything else — a JSON
    error page from a proxy, ``{"message": "temporarily unavailable"}`` — is not
    a result and must not be read as an empty one.
    """
    if not isinstance(payload, dict) or not isinstance(payload.get("output"), list):
        return False
    outputs = payload["output"]
    if not outputs:
        return True
    first = outputs[0]
    if not isinstance(first, dict):
        return False
    records = first.get("records")
    if records is None and "affectedrows" in first:
        # DDL/DML on 1.x: a successful statement that returns no rows.
        return True
    if isinstance(records, list):
        # 0.x shape: every record is a row, and nonempty rows need their schema.
        if any(not isinstance(record, (list, tuple)) for record in records):
            return False
        return not records or isinstance(first.get("schema"), dict)
    return (
        isinstance(records, dict)
        and isinstance(records.get("rows"), list)
        and isinstance(records.get("schema"), dict)
        and all(isinstance(row, (list, tuple)) for row in records["rows"])
    )


def rows_as_records(
    column_schemas: list[dict[str, str]] | list[str], rows: list[list[Any]]
) -> list[dict[str, Any]]:
    """Turn columnar rows into dicts keyed by column name — the shape tools return."""
    names = [column if isinstance(column, str) else column["name"] for column in column_schemas]
    return [dict(zip(names, row, strict=False)) for row in rows]


def is_timestamp_type(data_type: str) -> bool:
    return data_type.startswith(_TIMESTAMP_TYPE_PREFIX)


def is_numeric_type(data_type: str) -> bool:
    return data_type.startswith(_NUMERIC_TYPE_PREFIXES)


def epoch_seconds(value: Any, data_type: str) -> Any:
    """Convert a timestamp column value to epoch seconds; other values pass through.

    GreptimeDB renders timestamps as integers in the column's own resolution
    (``TimestampMillisecond`` is epoch milliseconds, and so on). A string value
    is returned unchanged for callers that prefer the server's own rendering.
    """
    divisor = _TIMESTAMP_DIVISORS.get(data_type)
    if divisor is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return value
    return value / divisor


def iso_from_epoch_seconds(seconds: Any) -> Any:
    """ISO-8601 (UTC) for a number of epoch seconds; anything else is returned as-is."""
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
        return seconds
    return datetime.fromtimestamp(float(seconds), tz=UTC).isoformat()


def error_message(body: str) -> str:
    """The ``error`` field of a GreptimeDB error body, or the bounded raw text."""
    try:
        payload = json.loads(body) if body else None
    except ValueError:
        payload = None
    if isinstance(payload, dict) and payload.get("error"):
        return str(payload["error"])[:_ERROR_BODY_CHARS]
    return body.strip().replace("\n", " ")[:_ERROR_BODY_CHARS]


def series_from_columns(
    column_schemas: list[dict[str, str]], rows: list[list[Any]]
) -> list[dict[str, Any]]:
    """Group a columnar PromQL result (1.x) into ``[{"metric", "values"}]`` series.

    The timestamp column is the one whose ``data_type`` is a timestamp; numeric
    columns are values and every other column is a tag. Each distinct tag set
    (per value column, when there are several) becomes one series with
    ``values`` as ``[[epoch_seconds, value], ...]`` sorted by time.
    """
    time_index = next(
        (i for i, c in enumerate(column_schemas) if is_timestamp_type(c["data_type"])), None
    )
    if time_index is None:
        return []
    value_indexes = [i for i, c in enumerate(column_schemas) if is_numeric_type(c["data_type"])]
    tag_indexes = [
        i for i in range(len(column_schemas)) if i != time_index and i not in value_indexes
    ]
    # One series per tag set and value column; a result with no numeric column
    # (labels-only) still yields one series carrying the timestamps alone.
    targets: list[tuple[int, str]] = [(i, column_schemas[i]["name"]) for i in value_indexes] or [
        (-1, "")
    ]

    grouped: dict[tuple[str, str], list[tuple[float, Any]]] = {}
    for row in rows:
        if len(row) < len(column_schemas):
            continue
        tags = {column_schemas[i]["name"]: row[i] for i in tag_indexes}
        seconds = epoch_seconds(row[time_index], column_schemas[time_index]["data_type"])
        for i, value_name in targets:
            key = (json_dumps(tags), value_name)
            value = row[i] if i >= 0 else None
            grouped.setdefault(key, []).append((float(seconds), value))
    series = []
    for (tags_json, value_name), points in grouped.items():
        metric: dict[str, Any] = {**json_loads(tags_json)}
        if value_name:
            metric["__name__"] = value_name
        series.append({"metric": metric, "values": [list(p) for p in sorted(points)]})
    return series


def parse_promql_payload(payload: Any) -> dict[str, Any]:
    """Normalize either PromQL wire format into ``{series, series_count, result_type}``."""
    if isinstance(payload, dict) and isinstance(payload.get("output"), list):
        # 1.x answers PromQL in the SQL columnar shape; anything else that carries
        # an ``output`` key is not a result (a gateway page, a malformed body) and
        # must not read as "no series matched".
        if not has_record_set(payload):
            return {
                "success": False,
                "error": "GreptimeDB returned a PromQL response without a record set.",
            }
        column_schemas = column_schemas_from_sql_payload(payload)
        rows = rows_from_sql_payload(payload)
        if rows and (not column_schemas or any(len(row) != len(column_schemas) for row in rows)):
            return {
                "success": False,
                "error": (
                    "GreptimeDB returned PromQL rows that do not match their column schema "
                    f"({len(column_schemas)} columns, {len(rows)} rows)"
                ),
            }
        series = series_from_columns(column_schemas, rows)
        return {
            "success": True,
            "result_type": "matrix",
            "series": series,
            "series_count": len(series),
        }
    if not isinstance(payload, dict):
        return {"success": False, "error": "GreptimeDB returned a non-object PromQL response."}
    if payload.get("status") != "success":
        error = str(payload.get("error") or "PromQL query failed")[:_ERROR_BODY_CHARS]
        return {"success": False, "error": error, "error_type": payload.get("errorType")}
    data = payload.get("data")
    data = data if isinstance(data, dict) else {}
    series = []
    for item in data.get("result") or []:
        if not isinstance(item, dict):
            continue
        points = item.get("values")
        if points is None and item.get("value") is not None:
            points = [item["value"]]
        series.append(
            {
                "metric": item.get("metric") if isinstance(item.get("metric"), dict) else {},
                "values": [
                    list(point) for point in (points or []) if isinstance(point, (list, tuple))
                ],
            }
        )
    return {
        "success": True,
        "result_type": data.get("resultType"),
        "series": series,
        "series_count": len(series),
    }


def json_safe_rows(rows: list[list[Any]]) -> list[list[Any]]:
    """Rows as JSON-safe values: bytes become base64 text, everything else passes through."""
    return [
        [
            base64.b64encode(value).decode("ascii")
            if isinstance(value, (bytes, bytearray))
            else value
            for value in row
        ]
        for row in rows
    ]


def json_dumps(value: Any) -> str:
    return json.dumps(value, sort_keys=True, default=str)


def json_loads(text: str) -> Any:
    return json.loads(text)


__all__ = [
    "column_schemas_from_sql_payload",
    "epoch_seconds",
    "error_message",
    "has_record_set",
    "iso_from_epoch_seconds",
    "json_safe_rows",
    "is_numeric_type",
    "is_timestamp_type",
    "parse_promql_payload",
    "records_from_sql_payload",
    "rows_as_records",
    "rows_from_sql_payload",
    "series_from_columns",
]
