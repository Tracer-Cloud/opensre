"""GreptimeDB table discovery tool.

The counterpart of Grafana's ``query_grafana_service_names``: it lets the model
learn which databases, tables, and columns exist — with GreptimeDB's semantic
types (TAG / TIMESTAMP / FIELD) — before the logs, traces, or SQL tools guess.
"""

from __future__ import annotations

from typing import Any

from core.domain.types.evidence import record_evidence_entry
from core.tool import SideEffectLevel
from core.tool_framework import tool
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
from integrations.greptimedb.output_masking import (
    mask_tool_output,
    masked_tool_unavailable,
    unmask_tool_input,
)
from integrations.greptimedb.sql_builder import (
    describe_records_to_columns,
    quote_qualified_name,
    quote_string,
)

SOURCE = "greptimedb_tables"
EVIDENCE_LABEL = "GreptimeDB Tables"
DEFAULT_LIMIT = 200
#: GreptimeDB's own housekeeping tables; hidden unless ``include_system`` is set.
_SYSTEM_SCHEMAS: tuple[str, ...] = ("information_schema", "greptime_private")
_TABLES_SQL = (
    "SELECT table_schema, table_name, table_type FROM information_schema.tables "
    "WHERE table_schema NOT IN ({excluded}){schema_filter} "
    "ORDER BY table_schema, table_name LIMIT {limit}"
)
_NOT_CONFIGURED = (
    "GreptimeDB is not configured. Run `opensre integrations setup greptimedb` "
    "or set GREPTIMEDB_URL."
)


def _tables_extract_params(sources: dict[str, dict]) -> dict[str, Any]:
    return {
        **greptimedb_extract_params(sources),
        "_instances": instances_from_sources(sources),
        "limit": DEFAULT_LIMIT,
    }


def _citation(what: str, output: dict[str, Any]) -> str:
    """One citation shape for describing and listing: the instance is named unless it is the default."""
    instance = str(output.get("instance") or "")
    return f"{what} on instance {instance}" if instance and instance != "default" else what


def _map_list_greptimedb_tables(
    evidence: dict[str, Any], output: dict[str, Any], _tool_input: dict[str, Any]
) -> None:
    if not output.get("available"):
        return
    if output.get("table"):
        count = int(output.get("column_count", 0) or 0)
        if count:
            record_evidence_entry(
                evidence,
                source="list_greptimedb_tables",
                label=EVIDENCE_LABEL,
                summary=_citation(f"{count} column(s) of {output['table']}", output),
            )
        return
    tables = output.get("tables") or []
    if tables:
        where = f" in {output['schema']}" if output.get("schema") else ""
        record_evidence_entry(
            evidence,
            source="list_greptimedb_tables",
            label=EVIDENCE_LABEL,
            summary=_citation(f"{len(tables)} table(s){where}", output),
        )


_TABLES_ANTI_EXAMPLES = (
    "Do not guess table or column names in the other GreptimeDB tools; call this first.",
    "Do not use for log or metric data itself — it only lists databases, tables, and columns.",
)


@tool(
    name="list_greptimedb_tables",
    display_name="GreptimeDB tables",
    source="greptimedb",
    side_effect_level=SideEffectLevel.READ_ONLY,
    concurrency_safe=True,
    tags=("observability", "discovery"),
    description=(
        "List GreptimeDB databases and tables (optionally one schema), or describe one table's "
        "columns with their TAG/TIMESTAMP/FIELD semantic types."
    ),
    use_cases=[
        "Finding the log or spans table name before querying it",
        "Learning which metric tables exist and what tags they carry",
        "Checking a table's time column before writing SQL",
    ],
    anti_examples=list(_TABLES_ANTI_EXAMPLES),
    requires=[],
    input_schema={
        "type": "object",
        "properties": {
            "schema": {
                "type": "string",
                "description": "Restrict the listing to one schema/database",
            },
            "table": {
                "type": "string",
                "description": "Describe this table (columns + semantic types) instead of listing tables",
            },
            "instance": {
                "type": "string",
                "description": "Named connection from GREPTIMEDB_INSTANCES (defaults to the first one); unknown names are refused",
            },
            "include_system": {
                "type": "boolean",
                "default": False,
                "description": "Include GreptimeDB's internal schemas",
            },
            "limit": {"type": "integer", "default": DEFAULT_LIMIT},
        },
        "required": [],
    },
    injected_params=("_instances", "endpoint", "database", "timeout_seconds", "max_results"),
    is_available=greptimedb_available_or_backend,
    extract_params=_tables_extract_params,
    evidence_mapper=_map_list_greptimedb_tables,
)
def list_greptimedb_tables(
    schema: str = "",
    table: str = "",
    include_system: bool = False,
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
    """List GreptimeDB databases/tables, or describe one table."""
    instance, schema, table = unmask_tool_input((instance, schema, table))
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
        return masked_tool_unavailable(SOURCE, problem, tables=[])
    config = GreptimeDBConfig(**connection)
    conflict = config.auth_conflict()
    if not config.is_configured or conflict:
        return masked_tool_unavailable(SOURCE, conflict or _NOT_CONFIGURED, tables=[])
    effective_limit = clamp_limit(limit, config.max_results)
    schema = (schema or "").strip()
    table = (table or "").strip()
    if table:
        try:
            qualified_table = quote_qualified_name(table)
        except ValueError as exc:
            # Refused here, before any request: a model-supplied name is never SQL syntax.
            return masked_tool_unavailable(SOURCE, f"Invalid table name: {exc}", table=table)

    with GreptimeDBClient(config) as client:
        if table:
            described = client.sql(f"DESCRIBE {qualified_table}")
            if not described["success"]:
                return masked_tool_unavailable(
                    SOURCE, f"Could not describe {table}: {described['error']}", table=table
                )
            columns = describe_records_to_columns(described["records"])
            keys = {
                str(record.get("Column", "")): str(record.get("Key", ""))
                for record in described["records"]
            }
            return mask_tool_output(
                {
                    "source": SOURCE,
                    "available": True,
                    "instance": instance_name,
                    "table": table,
                    "columns": [
                        {
                            "name": c.name,
                            "data_type": c.data_type,
                            "semantic_type": c.semantic_type,
                            "key": keys.get(c.name, ""),
                        }
                        for c in columns
                    ],
                    "column_count": len(columns),
                }
            )

        databases_result = client.sql("SHOW DATABASES")
        excluded = [quote_string(name) for name in (() if include_system else _SYSTEM_SCHEMAS)]
        statement = _TABLES_SQL.format(
            excluded=", ".join(excluded) or quote_string(""),
            schema_filter=f" AND table_schema = {quote_string(schema)}" if schema else "",
            limit=effective_limit,
        )
        tables_result = client.sql(statement)

    if not tables_result["success"]:
        return masked_tool_unavailable(SOURCE, tables_result["error"], tables=[])
    tables = [
        {
            "schema": str(record.get("table_schema", "")),
            "name": str(record.get("table_name", "")),
            "type": str(record.get("table_type", "")),
        }
        for record in tables_result["records"]
    ]
    output: dict[str, Any] = {
        "source": SOURCE,
        "available": True,
        "instance": instance_name,
        "schema": schema,
        "databases": [str(row[0]) for row in databases_result.get("rows", [])]
        if databases_result.get("success")
        else [],
        "tables": tables,
        "count": len(tables),
        "effective_limit": effective_limit,
    }
    if not tables:
        output["message"] = f"No tables found in {schema}." if schema else "No tables found."
    elif len(tables) >= effective_limit:
        output["truncation_note"] = (
            f"listing capped at {effective_limit} tables; pass a schema to narrow"
        )
    # Database, schema and table names are identifiers too: mask them like every other result.
    return mask_tool_output(output)


__all__ = ["EVIDENCE_LABEL", "SOURCE", "list_greptimedb_tables"]
