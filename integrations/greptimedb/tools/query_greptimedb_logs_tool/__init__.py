"""Registry entrypoint for query_greptimedb_logs."""

from __future__ import annotations

from integrations.greptimedb.tools.query_greptimedb_logs_tool.tool import query_greptimedb_logs

TOOL_MODULES = ("tool",)

__all__ = ["TOOL_MODULES", "query_greptimedb_logs"]
