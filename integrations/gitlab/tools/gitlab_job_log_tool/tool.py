"""GitLab CI job log tool."""

from __future__ import annotations

from http import HTTPStatus
from typing import Any

import httpx

from core.domain.types.tools import ToolSurface
from core.tool import SideEffectLevel, report_run_error
from core.tool_framework import tool
from core.tool_framework.utils import (
    code_host_unavailable_payload,
    tool_access_denied,
    tool_missing_data,
    tool_transport_failure,
)
from infrastructure.safety.secret_redaction import redact_text
from integrations.gitlab.client import get_gitlab_job_trace
from integrations.gitlab.tools.gitlab_commits_tool import (
    _gitlab_available,
    _gl_creds,
    _resolve_config,
)


def _get_gitlab_job_log_extract_params(sources: dict[str, dict]) -> dict[str, Any]:
    gl = sources["gitlab"]
    return _gl_creds(gl)


def _report_job_log_error(exc: BaseException, *, project_id: str, job_id: int) -> None:
    """Send a job log failure the user cannot fix (server, transport, bug) to Sentry."""
    report_run_error(
        exc,
        tool_name="get_gitlab_job_log",
        source="gitlab",
        component="integrations.gitlab.tools.gitlab_job_log_tool.tool",
        method="get_gitlab_job_trace",
        extras={"project_id": project_id, "job_id": job_id},
    )


@tool(
    name="get_gitlab_job_log",
    source="gitlab",
    side_effect_level=SideEffectLevel.READ_ONLY,
    description="Fetch the console log for a specific GitLab CI job.",
    use_cases=[
        "Reading the log of a failed CI job to find the command or error that broke it",
        "Confirming why a pipeline found with list_gitlab_pipelines failed without opening GitLab",
    ],
    requires=["project_id", "job_id"],
    surfaces=(ToolSurface.CHAT,),
    input_schema={
        "type": "object",
        "properties": {
            "project_id": {"type": "string"},
            "job_id": {"type": "integer"},
        },
        "required": ["project_id", "job_id"],
        "additionalProperties": False,
    },
    is_available=_gitlab_available,
    extract_params=_get_gitlab_job_log_extract_params,
    injected_params=("gitlab_url", "gitlab_token"),
)
def get_gitlab_job_log(
    project_id: str,
    job_id: int,
    gitlab_url: str | None = None,
    gitlab_token: str | None = None,
) -> dict[str, Any]:
    """Fetch the console log for a specific GitLab CI job."""
    config = _resolve_config(gitlab_url, gitlab_token)
    if config is None:
        return code_host_unavailable_payload(
            source="gitlab",
            integration_name="gitlab",
            empty_key="log",
            empty_value="",
        )

    try:
        result = get_gitlab_job_trace(
            config=config,
            project_id=project_id,
            job_id=job_id,
        )
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        message = f"GitLab returned HTTP {status} while fetching the job log."

        if status == HTTPStatus.NOT_FOUND:
            return tool_missing_data("gitlab", message, log="")
        if status in (HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN):
            return tool_access_denied("gitlab", message, log="")
        _report_job_log_error(exc, project_id=project_id, job_id=job_id)
        return tool_transport_failure("gitlab", message, log="")

    except Exception as exc:
        _report_job_log_error(exc, project_id=project_id, job_id=job_id)
        return tool_transport_failure(
            "gitlab",
            "Could not complete the GitLab job log request.",
            log="",
        )

    return {"source": "gitlab", "available": True, "log": redact_text(result)}
