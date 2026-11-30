"""Registry entrypoint for query_greptimedb_traces."""

from __future__ import annotations

from integrations.greptimedb.tools.query_greptimedb_traces_tool.tool import query_greptimedb_traces

TOOL_MODULES = ("tool",)

__all__ = ["TOOL_MODULES", "query_greptimedb_traces"]
