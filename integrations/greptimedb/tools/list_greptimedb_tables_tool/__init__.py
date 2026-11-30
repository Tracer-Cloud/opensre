"""Registry entrypoint for list_greptimedb_tables."""

from __future__ import annotations

from integrations.greptimedb.tools.list_greptimedb_tables_tool.tool import list_greptimedb_tables

TOOL_MODULES = ("tool",)

__all__ = ["TOOL_MODULES", "list_greptimedb_tables"]
