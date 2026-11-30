"""Tests for the GitLab job log tool."""

from __future__ import annotations

from http import HTTPStatus
from unittest.mock import MagicMock, patch

import httpx

from core.domain.types.tools import ToolSurface
from integrations.gitlab.tools.gitlab_job_log_tool.tool import get_gitlab_job_log


def test_run_happy_path_returns_log() -> None:
    config = MagicMock()
    fake_log = "Running pytest\npassword=demo123\nFAILED\n"
    expected_log = "Running pytest\n[REDACTED:password]\nFAILED\n"

    with (
        patch(
            "integrations.gitlab.tools.gitlab_job_log_tool.tool._resolve_config",
            return_value=config,
        ),
        patch(
            "integrations.gitlab.tools.gitlab_job_log_tool.tool.get_gitlab_job_trace",
            return_value=fake_log,
        ) as mock_fn,
    ):
        result = get_gitlab_job_log(project_id="42", job_id=456)

    assert result["available"] is True
    assert result["source"] == "gitlab"
    assert result["log"] == expected_log
    mock_fn.assert_called_once_with(config=config, project_id="42", job_id=456)


def test_run_returns_missing_data_when_job_log_is_not_found() -> None:
    request = httpx.Request("GET", "https://gitlab.example.com/api/v4/projects/42/jobs/456/trace")
    response = httpx.Response(HTTPStatus.NOT_FOUND, request=request)
    error = httpx.HTTPStatusError("Not found", request=request, response=response)

    with (
        patch(
            "integrations.gitlab.tools.gitlab_job_log_tool.tool._resolve_config",
            return_value=MagicMock(),
        ),
        patch(
            "integrations.gitlab.tools.gitlab_job_log_tool.tool.get_gitlab_job_trace",
            side_effect=error,
        ),
    ):
        result = get_gitlab_job_log(project_id="42", job_id=456)

    assert result["available"] is False
    assert result["failure_state"] == "missing_data"
    assert "HTTP 404" in result["error"]
    assert result["log"] == ""


def test_the_tool_is_registered_for_chat() -> None:
    from tools.registry import get_registered_tool

    registered = get_registered_tool("get_gitlab_job_log")

    assert registered is not None
    assert ToolSurface.CHAT in registered.surfaces
    assert set(registered.public_input_schema["properties"]) == {"project_id", "job_id"}
    assert set(registered.public_input_schema["required"]) == {"project_id", "job_id"}
