"""``opensre mcp``: run OpenSRE as an MCP server for coding agents."""

from __future__ import annotations

import click


@click.group(name="mcp")
def mcp_command() -> None:
    """Run OpenSRE as an MCP server for coding agents."""


@mcp_command.command(name="serve")
@click.option(
    "--allowed-tool",
    "allowed_tools",
    multiple=True,
    metavar="TOOL",
    help="Authorize a gated OpenSRE tool for every call. Repeat as needed.",
)
@click.option(
    "--allow-ci-fixes",
    is_flag=True,
    help="Offer fix_failing_ci, which pushes CI fixes to pull request or repair branches.",
)
@click.option(
    "--dangerously-bypass-approvals",
    is_flag=True,
    help="Authorize every approval-gated tool for every call.",
)
def serve_command(
    allowed_tools: tuple[str, ...],
    allow_ci_fixes: bool,
    dangerously_bypass_approvals: bool,
) -> None:
    """Serve OpenSRE's CI/CD tools over MCP on stdin and stdout.

    Add it to an MCP client, for example:

        claude mcp add opensre -- opensre mcp serve
    """
    if allowed_tools and dangerously_bypass_approvals:
        raise click.UsageError(
            "--allowed-tool cannot be combined with --dangerously-bypass-approvals."
        )
    if allowed_tools:
        from surfaces.cli.ask.approval import unknown_allowed_tools

        unknown = unknown_allowed_tools(allowed_tools)
        if unknown:
            raise click.BadParameter(
                f"unknown registered tool name(s): {', '.join(unknown)}",
                param_hint="--allowed-tool",
            )

    from surfaces.cli.mcp_server import (
        McpServerAuthority,
        build_server,
        route_diagnostics_to_stderr,
    )

    route_diagnostics_to_stderr()

    server = build_server(
        McpServerAuthority(
            allowed_tools=allowed_tools,
            bypass_approvals=dangerously_bypass_approvals,
            allow_ci_fixes=allow_ci_fixes,
        )
    )
    click.echo("OpenSRE MCP server ready on stdio.", err=True)
    server.run("stdio")


__all__ = ["mcp_command"]
