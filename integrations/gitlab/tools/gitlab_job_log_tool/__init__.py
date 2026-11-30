"""Registry entrypoint for the GitLab job log tool."""

from __future__ import annotations

from integrations.gitlab.tools.gitlab_job_log_tool.tool import get_gitlab_job_log

TOOL_MODULES = ("tool",)

__all__ = ["TOOL_MODULES", "get_gitlab_job_log"]
