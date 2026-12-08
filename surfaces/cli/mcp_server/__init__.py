"""OpenSRE's own MCP server, started by ``opensre mcp serve``."""

from surfaces.cli.mcp_server.diagnostics import route_diagnostics_to_stderr
from surfaces.cli.mcp_server.server import build_server
from surfaces.cli.mcp_server.turns import McpServerAuthority

__all__ = ["McpServerAuthority", "build_server", "route_diagnostics_to_stderr"]
