"""Tests for GitLabMRsTool (function-based, @tool decorated)."""

from __future__ import annotations

from http import HTTPStatus
from typing import Any
from unittest.mock import MagicMock, patch

import httpx
import pytest

from integrations.gitlab.tools.gitlab_mrs_tool import _map_list_gitlab_mrs, list_gitlab_mrs
from tests.tools.conftest import BaseToolContract, mock_agent_state


class TestGitLabMRsToolContract(BaseToolContract):
    def get_tool_under_test(self):
        return list_gitlab_mrs.__opensre_registered_tool__


def test_is_available_requires_connection_and_project_id() -> None:
    rt = list_gitlab_mrs.__opensre_registered_tool__
    assert rt.is_available({"gitlab": {"connection_verified": True, "project_id": "42"}}) is True
    assert rt.is_available({"gitlab": {"connection_verified": True}}) is False
    assert rt.is_available({"gitlab": {"project_id": "42"}}) is False
    assert rt.is_available({}) is False


def test_extract_params_maps_fields() -> None:
    rt = list_gitlab_mrs.__opensre_registered_tool__
    sources = mock_agent_state(
        {
            "gitlab": {
                "connection_verified": True,
                "project_id": "42",
                "updated_after": "2026-01-01T00:00:00Z",
                "target_branch": "release",
                "gitlab_url": "https://gitlab.example.com",
                "gitlab_token": "glpat-test",
            }
        }
    )
    params = rt.extract_params(sources)
    assert params["project_id"] == "42"
    assert params["updated_after"] == "2026-01-01T00:00:00Z"
    assert params["target_branch"] == "release"
    assert params["per_page"] == 10
    assert params["gitlab_url"] == "https://gitlab.example.com"
    assert params["gitlab_token"] == "glpat-test"


def test_extract_params_maps_local_store_credentials() -> None:
    rt = list_gitlab_mrs.__opensre_registered_tool__
    sources = mock_agent_state(
        {
            "gitlab": {
                "connection_verified": True,
                "project_id": "42",
                "base_url": "https://gitlab.example.com/api/v4",
                "auth_token": "glpat-store",
            }
        }
    )
    params = rt.extract_params(sources)
    assert params["gitlab_url"] == "https://gitlab.example.com/api/v4"
    assert params["gitlab_token"] == "glpat-store"


def test_extract_params_defaults_target_branch_to_main() -> None:
    rt = list_gitlab_mrs.__opensre_registered_tool__
    sources = mock_agent_state(
        {
            "gitlab": {
                "connection_verified": True,
                "project_id": "42",
                "updated_after": "2026-01-01T00:00:00Z",
            }
        }
    )
    params = rt.extract_params(sources)
    assert params["target_branch"] == "main"


def test_extract_params_defaults_updated_after_to_empty_string() -> None:
    rt = list_gitlab_mrs.__opensre_registered_tool__
    sources = mock_agent_state(
        {
            "gitlab": {
                "connection_verified": True,
                "project_id": "42",
            }
        }
    )
    params = rt.extract_params(sources)
    assert params["updated_after"] == ""


def test_schema_does_not_expose_gitlab_credentials_as_model_inputs() -> None:
    rt = list_gitlab_mrs.__opensre_registered_tool__

    assert "gitlab_url" not in rt.input_schema["properties"]
    assert "gitlab_token" not in rt.input_schema["properties"]


def test_run_returns_unavailable_when_config_missing() -> None:
    with patch("integrations.gitlab.tools.gitlab_mrs_tool._resolve_config", return_value=None):
        result = list_gitlab_mrs(project_id="42")
    assert result["available"] is False
    assert "not configured" in result["error"]
    assert result["mrs"] == []


@pytest.mark.parametrize(
    ("filters", "expected_state"),
    [({}, "merged"), ({"state": "opened"}, "opened")],
)
def test_run_queries_mrs_by_state(filters: dict[str, str], expected_state: str) -> None:
    fake_mrs = [
        {"iid": 1, "title": "fix: deploy bug"},
        {"iid": 2, "title": "feat: new endpoint"},
    ]
    schema = list_gitlab_mrs.__opensre_registered_tool__.public_input_schema
    assert expected_state in schema["properties"]["state"]["enum"]
    assert "state" not in schema["required"]

    response = httpx.Response(
        HTTPStatus.OK, json=fake_mrs, request=httpx.Request("GET", "https://gitlab.example.com")
    )
    with patch("integrations.gitlab.client.httpx.request", return_value=response) as request:
        result = list_gitlab_mrs(
            project_id="42",
            gitlab_url="https://gitlab.example.com",
            gitlab_token="test-token",
            **filters,
        )

    assert dict(request.call_args.kwargs["params"])["state"] == expected_state
    assert result["available"] is True
    assert result["source"] == "gitlab"
    assert result["mrs"] == fake_mrs


def test_run_error_path_returns_empty_mrs_when_integration_returns_empty() -> None:
    with (
        patch(
            "integrations.gitlab.tools.gitlab_mrs_tool._resolve_config",
            return_value=MagicMock(),
        ),
        patch("integrations.gitlab.tools.gitlab_mrs_tool.get_gitlab_mrs", return_value=[]),
    ):
        result = list_gitlab_mrs(project_id="42")
    assert result["available"] is True
    assert result["mrs"] == []


class TestMapListGitlabMrs:
    def test_records_plain_count_with_target_branch(self) -> None:
        evidence: dict[str, Any] = {}

        _map_list_gitlab_mrs(
            evidence,
            {"available": True, "mrs": [{"id": 1}, {"id": 2}]},
            {"per_page": 10, "target_branch": "main"},
        )

        entries = evidence["catalog_entries"]
        assert len(entries) == 1
        assert entries[0]["source"] == "list_gitlab_mrs"
        assert entries[0]["summary"] == "2 merge request(s) targeting 'main'"

    def test_qualifies_count_when_saturated(self) -> None:
        evidence: dict[str, Any] = {}

        _map_list_gitlab_mrs(
            evidence,
            {"available": True, "mrs": [{"id": i} for i in range(10)]},
            {"per_page": 10, "target_branch": "main"},
        )

        assert evidence["catalog_entries"][0]["summary"] == "10+ merge request(s) targeting 'main'"

    def test_records_nothing_when_no_mrs(self) -> None:
        evidence: dict[str, Any] = {}

        _map_list_gitlab_mrs(evidence, {"available": True, "mrs": []}, {})

        assert "catalog_entries" not in evidence

    def test_records_nothing_on_unavailable_result(self) -> None:
        evidence: dict[str, Any] = {}

        _map_list_gitlab_mrs(evidence, {"available": False, "error": "not configured"}, {})

        assert "catalog_entries" not in evidence
