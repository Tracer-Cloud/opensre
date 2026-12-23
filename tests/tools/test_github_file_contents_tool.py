"""Tests for GitHubFileContentsTool (function-based, @tool decorated)."""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import mcp_types as types

import integrations.github.mcp as github_mcp_module
from integrations.github.tools.file_contents import get_github_file_contents
from tests.tools.conftest import BaseToolContract, mock_agent_state


class TestGitHubFileContentsToolContract(BaseToolContract):
    def get_tool_under_test(self):
        return get_github_file_contents.__opensre_registered_tool__


def test_is_available_requires_owner_repo_path() -> None:
    rt = get_github_file_contents.__opensre_registered_tool__
    assert (
        rt.is_available(
            {
                "github": {
                    "connection_origin": "webapp",
                    "auth_token": "app-token",
                    "connection_verified": True,
                    "owner": "org",
                    "repo": "repo",
                    "path": "main.py",
                }
            }
        )
        is True
    )
    assert (
        rt.is_available(
            {
                "github": {
                    "connection_origin": "webapp",
                    "auth_token": "app-token",
                    "connection_verified": True,
                    "owner": "org",
                    "repo": "repo",
                }
            }
        )
        is False
    )
    assert rt.is_available({}) is False


def test_extract_params_maps_fields() -> None:
    rt = get_github_file_contents.__opensre_registered_tool__
    sources = mock_agent_state()
    params = rt.extract_params(sources)
    assert params["path"] == "src/main.py"


def test_run_happy_path() -> None:
    fake_result = {
        "is_error": False,
        "tool": "get_file_contents",
        "arguments": {},
        "text": "file content",
        "structured_content": {"name": "main.py", "content": "def main(): pass"},
        "content": [],
    }
    mock_config = MagicMock()
    with (
        patch("integrations.github.helpers.github_mcp_config_from_env", return_value=None),
        patch(
            "integrations.github.helpers.build_github_mcp_config",
            return_value=mock_config,
        ),
        patch(
            "integrations.github.tools.file_contents.call_github_mcp_tool", return_value=fake_result
        ),
    ):
        result = get_github_file_contents(
            github_connection_origin="webapp",
            owner="org",
            repo="repo",
            path="main.py",
            github_url="http://mcp",
            github_mode="streamable-http",
            github_token="tok",
        )
    assert result["available"] is True
    assert result["file"]["name"] == "main.py"


def test_run_falls_back_to_resource_text_when_structured_content_absent() -> None:
    """Regression: the real GitHub Copilot MCP server never populates
    structuredContent for get_file_contents — confirmed live. Its `text` is a
    status line ("successfully downloaded..."), not JSON, so the fallback has
    to read the file body from the resource_text content item instead."""
    fake_result = {
        "is_error": False,
        "tool": "get_file_contents",
        "arguments": {},
        "text": "successfully downloaded text file (SHA: abc123)",
        "structured_content": None,
        "content": [
            {"type": "text", "text": "successfully downloaded text file (SHA: abc123)"},
            {
                "type": "resource_text",
                "uri": "repo://org/repo/sha/abc123/contents/main.py",
                "text": "def main(): pass",
            },
        ],
    }
    mock_config = MagicMock()
    with (
        patch("integrations.github.helpers.github_mcp_config_from_env", return_value=None),
        patch(
            "integrations.github.helpers.build_github_mcp_config",
            return_value=mock_config,
        ),
        patch(
            "integrations.github.tools.file_contents.call_github_mcp_tool", return_value=fake_result
        ),
    ):
        result = get_github_file_contents(
            github_connection_origin="webapp",
            owner="org",
            repo="repo",
            path="main.py",
            github_url="http://mcp",
            github_mode="streamable-http",
            github_token="tok",
        )
    assert result["available"] is True
    assert result["file"]["content"] == "def main(): pass"


def test_run_preserves_resource_link_for_large_files() -> None:
    """Large files (>=1 MB) return a TextContent notice plus a ResourceLink; keep link metadata."""
    notice = "too large to display inline; download from https://example.test/raw/dump.json"
    call_result = types.CallToolResult(
        isError=False,
        content=[
            types.TextContent(type="text", text=notice),
            types.ResourceLink(
                uri="repo://org/repo/sha/abc123/contents/data/dump.json",
                name="data/dump.json",
                mimeType="application/json",
                size=2097152,
            ),
        ],
    )

    @asynccontextmanager
    async def _fake_open(_config: Any):
        session = MagicMock()
        session.call_tool = AsyncMock(return_value=call_result)
        yield session

    with (
        patch("integrations.github.helpers.github_mcp_config_from_env", return_value=None),
        patch(
            "integrations.github.helpers.build_github_mcp_config",
            return_value=MagicMock(),
        ),
        patch("integrations.github.mcp._open_github_mcp_session", side_effect=_fake_open),
    ):
        result = get_github_file_contents(
            github_connection_origin="webapp",
            owner="org",
            repo="repo",
            path="data/dump.json",
            github_url="http://mcp",
            github_mode="streamable-http",
            github_token="tok",
        )

    assert result["available"] is True
    assert result["file"] is None
    assert result["text"] == notice
    assert result["content"] == [
        {"type": "text", "text": notice},
        {
            "type": "resource_link",
            "uri": "repo://org/repo/sha/abc123/contents/data/dump.json",
            "name": "data/dump.json",
            "mime_type": "application/json",
            "size": 2097152,
        },
    ]


def test_tool_result_to_dict_preserves_resource_link_variants_and_order() -> None:
    """Multi-item control verifying order, optional fields, and zero-byte size handling."""
    call_result = types.CallToolResult(
        isError=False,
        content=[
            types.TextContent(type="text", text="notice"),
            types.ResourceLink(
                uri="repo://org/repo/sha/abc/contents/a.bin",
                name="a.bin",
                title="Binary dump",
                description="Large build artifact",
                mimeType="application/octet-stream",
                size=0,
            ),
            types.ResourceLink(
                uri="repo://org/repo/sha/abc/contents/b.txt",
                name="b.txt",
            ),
            types.EmbeddedResource(
                type="resource",
                resource=types.TextResourceContents(
                    uri="repo://org/repo/sha/abc/contents/c.py",
                    text="x = 1",
                ),
            ),
        ],
    )

    normalized = github_mcp_module._tool_result_to_dict(call_result)
    assert normalized["text"] == "notice\nx = 1"
    assert normalized["content"] == [
        {"type": "text", "text": "notice"},
        {
            "type": "resource_link",
            "uri": "repo://org/repo/sha/abc/contents/a.bin",
            "name": "a.bin",
            "title": "Binary dump",
            "description": "Large build artifact",
            "mime_type": "application/octet-stream",
            "size": 0,
        },
        {
            "type": "resource_link",
            "uri": "repo://org/repo/sha/abc/contents/b.txt",
            "name": "b.txt",
        },
        {
            "type": "resource_text",
            "uri": "repo://org/repo/sha/abc/contents/c.py",
            "text": "x = 1",
        },
    ]
