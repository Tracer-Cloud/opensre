"""GreptimeDB read-only SQL tool.

For questions the structured tools do not express — a join across tables, a
``GROUP BY`` over a log table, ``SHOW TABLES`` — the model writes SQL. Every
statement passes :mod:`integrations.greptimedb.sql_guard` first: reads only,
one statement, and a row cap even when the statement has no ``LIMIT``.
"""

from __future__ import annotations

from typing import Any, cast

from core.domain.types.evidence import record_evidence_entry
from core.tool import SideEffectLevel
from core.tool_framework import tool
from infrastructure.text.truncation import truncate
from integrations.greptimedb.availability import greptimedb_available_or_backend
from integrations.greptimedb.client import GreptimeDBClient
from integrations.greptimedb.config import (
    DEFAULT_GREPTIMEDB_MAX_RESULTS,
    DEFAULT_GREPTIMEDB_TIMEOUT_SECONDS,
    GreptimeDBConfig,
    clamp_limit,
    greptimedb_extract_params,
)
from integrations.greptimedb.instances import connection as default_connection
from integrations.greptimedb.instances import instances_from_sources, resolve_connection
from integrations.greptimedb.normalization import (
    epoch_seconds,
    is_timestamp_type,
    iso_from_epoch_seconds,
    json_safe_rows,
    rows_as_records,
)
from integrations.greptimedb.output_masking import (
    mask_tool_output,
    masked_tool_unavailable,
    unmask_tool_input,
)
from integrations.greptimedb.sql_guard import guard_statement, is_wrappable, refusal_message

SOURCE = "greptimedb_sql"
EVIDENCE_LABEL = "GreptimeDB SQL"
DEFAULT_LIMIT = 100
_SQL_TRUNCATE_LEN = 120
_NOT_CONFIGURED = (
    "GreptimeDB is not configured. Run `opensre integrations setup greptimedb` "
    "or set GREPTIMEDB_URL."
)


def _sql_extract_params(sources: dict[str, dict]) -> dict[str, Any]:
    return {
        **greptimedb_extract_params(sources),
        "_instances": instances_from_sources(sources),
        "limit": DEFAULT_LIMIT,
    }


def _readable_records(
    column_schemas: list[dict[str, str]], rows: list[list[Any]]
) -> list[dict[str, Any]]:
    """Records with timestamp-typed columns rendered as ISO-8601 instead of raw epoch integers."""
    records = rows_as_records(column_schemas, json_safe_rows(rows))
    time_columns = {
        c["name"]: c["data_type"] for c in column_schemas if is_timestamp_type(c["data_type"])
    }
    if not time_columns:
        return records
    for record in records:
        for name, data_type in time_columns.items():
            seconds = epoch_seconds(record.get(name), data_type)
            rendered = iso_from_epoch_seconds(seconds)
            if rendered != record.get(name):
                record[name] = rendered
    return records


def _instance_suffix(output: dict[str, Any]) -> str:
    """Cite the named instance unless it is the default one."""
    instance = str(output.get("instance") or "")
    return f" on instance {instance}" if instance and instance != "default" else ""


def _map_query_greptimedb_sql(
    evidence: dict[str, Any], output: dict[str, Any], _tool_input: dict[str, Any]
) -> None:
    if not output.get("available"):
        return
    count = int(output.get("row_count", 0) or 0)
    if not count:
        return
    evidence["greptimedb_sql_result"] = output
    record_evidence_entry(
        evidence,
        source="query_greptimedb_sql",
        label=EVIDENCE_LABEL,
        summary=f"{count} row(s) for {truncate(str(output.get('sql', '')), _SQL_TRUNCATE_LEN)}"
        + _instance_suffix(output),
    )


_SQL_ANTI_EXAMPLES = (
    "Do not write — INSERT/UPDATE/DELETE/DDL are refused before any request is sent.",
    "Do not use for a plain log search — query_greptimedb_logs builds the SQL (and the columns) for you.",
    "Do not guess table or column names; list_greptimedb_tables lists them.",
)


@tool(
    name="query_greptimedb_sql",
    display_name="GreptimeDB SQL",
    source="greptimedb",
    side_effect_level=SideEffectLevel.READ_ONLY,
    concurrency_safe=True,
    tags=("observability", "sql"),
    description=(
        "Run one read-only SQL statement (SELECT, WITH, SHOW, DESCRIBE, EXPLAIN) against "
        "GreptimeDB; writes are refused, and results are capped to `limit` rows."
    ),
    use_cases=[
        "Aggregating a log table by service and severity over the incident window",
        "Joining spans with logs on trace_id",
        "Listing tables or describing a schema with SHOW / DESCRIBE",
    ],
    anti_examples=list(_SQL_ANTI_EXAMPLES),
    requires=["sql"],
    input_schema={
        "type": "object",
        "properties": {
            "sql": {"type": "string", "description": "One read-only SQL statement"},
            "instance": {
                "type": "string",
                "description": "Named connection from GREPTIMEDB_INSTANCES (defaults to the first one); unknown names are refused",
            },
            "limit": {
                "type": "integer",
                "default": DEFAULT_LIMIT,
                "description": "Row cap applied when the statement has no LIMIT",
            },
        },
        "required": ["sql"],
    },
    injected_params=("_instances", "endpoint", "database", "timeout_seconds", "max_results"),
    is_available=greptimedb_available_or_backend,
    extract_params=_sql_extract_params,
    evidence_mapper=_map_query_greptimedb_sql,
)
def query_greptimedb_sql(
    sql: str = "",
    instance: str = "",
    limit: int = DEFAULT_LIMIT,
    endpoint: str = "",
    database: str = "",
    username: str = "",
    password: str = "",
    timeout_seconds: float = DEFAULT_GREPTIMEDB_TIMEOUT_SECONDS,
    max_results: int = DEFAULT_GREPTIMEDB_MAX_RESULTS,
    _instances: Any = None,
    **_kwargs: Any,
) -> dict[str, Any]:
    """Run one read-only SQL statement against GreptimeDB."""
    instance, sql = unmask_tool_input((instance, sql))
    connection, instance_name, problem = resolve_connection(
        instance,
        _instances,
        default_connection(
            endpoint=endpoint,
            database=database,
            username=username,
            password=password,
            timeout_seconds=timeout_seconds,
            max_results=max_results,
        ),
    )
    if problem is not None:
        return masked_tool_unavailable(SOURCE, problem, sql=sql)
    config = GreptimeDBConfig(**connection)
    effective_limit = clamp_limit(limit, config.max_results)
    statement, refused = guard_statement(sql, effective_limit)
    if refused is not None:
        return masked_tool_unavailable(SOURCE, refusal_message(refused), sql=sql)
    conflict = config.auth_conflict()
    if not config.is_configured or conflict:
        return masked_tool_unavailable(SOURCE, conflict or _NOT_CONFIGURED, sql=sql)
    with GreptimeDBClient(config) as client:
        result = client.sql(statement)
    if not result["success"]:
        return masked_tool_unavailable(SOURCE, result["error"], sql=sql)
    # SELECT/WITH arrive with one lookahead row past the cap, so truncation is
    # exact; SHOW/DESCRIBE cannot be wrapped, so the cap is enforced on the
    # returned rows and a full page only means more rows *may* exist.
    returned = int(result["row_count"])
    rows = result["rows"][:effective_limit]
    row_count = len(rows)
    exact = is_wrappable(statement)
    truncated = returned > effective_limit if exact else row_count >= effective_limit
    output: dict[str, Any] = {
        "source": SOURCE,
        "available": True,
        "instance": instance_name,
        "sql": statement,
        "columns": result["column_schemas"],
        "records": _readable_records(result["column_schemas"], rows),
        "row_count": row_count,
        "effective_limit": effective_limit,
        "truncated": truncated,
        "truncation_exact": exact,
    }
    if row_count == 0:
        output["message"] = "The statement returned no rows."
    elif truncated:
        qualifier = (
            f"more than {effective_limit} rows match"
            if exact
            else f"row cap of {effective_limit} reached; more rows may match"
        )
        output["truncation_note"] = f"{qualifier} — narrow the statement or raise `limit`"
    return cast(dict[str, Any], mask_tool_output(output))


__all__ = ["EVIDENCE_LABEL", "SOURCE", "query_greptimedb_sql"]
