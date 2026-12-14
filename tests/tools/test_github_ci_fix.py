"""Tests for the GitHub CI remediation action tool."""

from __future__ import annotations

import sqlite3
from contextlib import nullcontext
from dataclasses import replace
from itertools import count
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

import integrations.github.tools.ci_fix.runner as runner
from core.agent_harness.tools.tool_context import (
    ACTION_TOOL_CONTEXT_RESOURCE_KEY,
    ActionToolScope,
)
from core.llm.types import ToolCall
from core.tool.contracts import AgentToolContext, RegisteredTool
from core.tool.execution import execute_tool_calls
from integrations.coding_agent import CodingResult
from integrations.git import PUSH_RULE_REJECTED, GitCommandError
from integrations.github.tools.ci_fix.context import (
    CI_TARGET_BRANCH,
    CiFixContext,
    FailingCheck,
    gather_branch_ci_fix_context,
    gather_ci_fix_context,
    parse_pr_url,
)
from integrations.github.tools.ci_fix.errors import (
    ERR_INVALID_INPUT,
    ERR_NO_FAILING_CHECKS,
    ERR_PR_NOT_OPEN,
    ERR_UNSUPPORTED_PR_BRANCH,
    GitHubCiFixError,
)
from integrations.github.tools.ci_fix.ship import PushResult, push_ci_fix
from integrations.github.tools.ci_fix.timing import PhaseTimer
from integrations.github.tools.ci_fix.tool import (
    _github_ci_fix_available,
    fix_github_pr_ci,
)
from integrations.github.tools.ci_fix.verification import (
    DEFAULT_POLL_INTERVAL_SECONDS,
    DEFAULT_REGISTRATION_SECONDS,
    DEFAULT_SETTLE_SECONDS,
    CheckState,
    CheckVerification,
)
from integrations.github.tools.ci_fix.worktree import (
    BranchWorktree,
    create_branch_checkout,
    create_branch_worktree,
)
from tests.tools.conftest import BaseToolContract
from tools.registry import clear_tool_registry_cache, get_registered_tool_map, get_registered_tools

_PR_PAYLOAD: dict[str, Any] = {
    "number": 4597,
    "title": "feat: add fixer",
    "url": "https://github.com/Tracer-Cloud/opensre/pull/4597",
    "headRefName": "feat/fix-ci",
    "headRefOid": "abc123",
    "headRepositoryOwner": {"login": "Tracer-Cloud"},
    "headRepository": {"name": "opensre", "nameWithOwner": "Tracer-Cloud/opensre"},
    "baseRefName": "main",
    "isCrossRepository": False,
    "mergeStateStatus": "CLEAN",
    "mergeable": "MERGEABLE",
    "state": "OPEN",
    "statusCheckRollup": [
        {
            "__typename": "CheckRun",
            "name": "test (integrations-and-misc)",
            "conclusion": "FAILURE",
            "detailsUrl": "https://github.com/Tracer-Cloud/opensre/actions/runs/1/job/2",
            "workflowName": "CI",
        },
        {
            "__typename": "CheckRun",
            "name": "quality",
            "conclusion": "SUCCESS",
            "detailsUrl": "https://github.com/Tracer-Cloud/opensre/actions/runs/1/job/3",
            "workflowName": "CI",
        },
    ],
}

_CTX = CiFixContext(
    owner="Tracer-Cloud",
    repo="opensre",
    number=4597,
    title="feat: add fixer",
    url="https://github.com/Tracer-Cloud/opensre/pull/4597",
    base_branch="main",
    head_branch="feat/fix-ci",
    head_sha="abc123",
    skipped_check_names=(),
    failing_checks=(
        FailingCheck(
            name="test (integrations-and-misc)",
            conclusion="failure",
            details_url="https://github.com/Tracer-Cloud/opensre/actions/runs/1/job/2",
            workflow_name="CI",
            run_id="1",
            job_id="2",
            log_excerpt="pytest failed",
        ),
    ),
    task="Fix CI.",
)


def test_clean_pr_is_a_successful_noop_in_tool_analytics(monkeypatch: pytest.MonkeyPatch) -> None:
    from core.events import tool_result_is_error
    from integrations.github.tools.ci_fix import runner

    captured: list[dict[str, Any]] = []
    monkeypatch.setattr(
        runner, "gather_ci_fix_context", lambda **_kw: replace(_CTX, failing_checks=())
    )
    monkeypatch.setattr(runner, "repair_workspace", lambda *_a, **_kw: nullcontext("/workspace"))
    monkeypatch.setattr(runner, "resumed_push", lambda *_a, **_kw: None)
    monkeypatch.setattr(runner, "resolve_github_token", lambda *_a: "fixture")
    monkeypatch.setattr(
        "infrastructure.analytics.capture.capture_agent_tool_call_completed",
        lambda **properties: captured.append(properties),
    )
    coding = MagicMock(side_effect=AssertionError("A clean PR must not run a coding agent"))
    monkeypatch.setattr(runner, "run_fix", coding)
    result = execute_tool_calls(
        [
            ToolCall(
                id="clean-pr",
                name="fix_github_pr_ci",
                input={
                    "owner": "Tracer-Cloud",
                    "repo": "opensre",
                    "pr_number": 4597,
                },
            )
        ],
        [_registered(fix_github_pr_ci)],
        {"github": {"connection_origin": "webapp", "auth_token": "app-token"}},
    )[0]
    assert result.is_error is False
    assert tool_result_is_error(result.details) is False
    assert result.details["work_outcome"]["status"] == "noop"
    assert result.details["checks_state"] is None
    assert result.details["branch_name"] is None
    assert captured[0]["is_error"] is False
    assert captured[0]["outcome"] == "ok"
    assert captured[0]["work_status"] == "noop"
    coding.assert_not_called()


_BRANCH_CTX = CiFixContext(
    owner="Tracer-Cloud",
    repo="opensre",
    number=None,
    title="",
    url="https://github.com/Tracer-Cloud/opensre/tree/main",
    base_branch="main",
    head_branch="main",
    head_sha="ea14998",
    skipped_check_names=(),
    failing_checks=(
        FailingCheck(
            name="CI",
            conclusion="failure",
            details_url="https://github.com/Tracer-Cloud/opensre/actions/runs/9",
            workflow_name="CI",
            run_id="9",
            log_excerpt="pytest failed",
        ),
    ),
    task="Fix CI on main.",
    target_kind=CI_TARGET_BRANCH,
    target_branch="main",
)


@pytest.fixture(autouse=True)
def _isolate_repair_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "integrations.github.tools.ci_fix.storage.database.database_path",
        lambda: tmp_path / "repairs.db",
    )
    monkeypatch.setattr(
        "integrations.github.tools.ci_fix.runner.ensure_head_revision", lambda *_a: None
    )
    # Fake workspaces have no git history; PR heads count as up to date unless a test says so.
    monkeypatch.setattr(
        "integrations.github.tools.ci_fix.runner.base_has_new_commits", lambda *_a, **_k: False
    )
    # Merge-decision requests are PR comments; a test that needs them patches them itself.
    monkeypatch.setattr(
        "integrations.github.tools.ci_fix.runner.reported_decision", lambda *_a, **_k: None
    )
    monkeypatch.setattr(
        "integrations.github.tools.ci_fix.runner.report_decision", lambda *_a, **_k: True
    )


def _registered(tool: Any) -> RegisteredTool:
    return tool.__opensre_registered_tool__


class TestGitHubCiFixContract(BaseToolContract):
    def get_tool_under_test(self) -> RegisteredTool:
        return _registered(fix_github_pr_ci)


def test_parse_pr_url_supports_github_pull_request_urls() -> None:
    parsed = parse_pr_url("https://github.com/Tracer-Cloud/opensre/pull/4597")

    assert parsed is not None
    assert parsed.owner == "Tracer-Cloud"
    assert parsed.repo == "opensre"
    assert parsed.number == 4597


def test_available_when_github_token_present(monkeypatch) -> None:
    monkeypatch.delenv("GITHUB_MCP_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    assert _github_ci_fix_available({}) is False

    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    assert _github_ci_fix_available({}) is False


def test_gather_ci_fix_context_builds_task_with_failing_logs() -> None:
    with (
        patch(
            "integrations.github.tools.ci_fix.context.run_gh_json",
            return_value=_PR_PAYLOAD,
        ) as pr_view,
        patch(
            "integrations.github.tools.ci_fix.context.run_gh_text",
            return_value="setup ok\nError: pytest failed\nsee report",
        ) as log_view,
    ):
        ctx = gather_ci_fix_context(
            owner="Tracer-Cloud",
            repo="opensre",
            pr_number=4597,
            github_token="tok",
        )

    assert ctx.number == 4597
    assert ctx.head_branch == "feat/fix-ci"
    assert ctx.skipped_check_names == ()
    assert ctx.failing_checks[0].name == "test (integrations-and-misc)"
    assert "pytest failed" in ctx.task
    assert "Head branch to edit and push: feat/fix-ci" in ctx.task
    pr_view.assert_called_once()
    log_view.assert_called_once()
    assert log_view.call_args.args[0] == ["run", "view", "1", "--log", "--job", "2"]


def test_gather_branch_normalizes_origin_prefix_and_builds_repair_task() -> None:
    branch_payload = {"sha": "ea14998abcdef"}
    runs_payload = {
        "runs": [
            {
                "databaseId": 32866423007,
                "name": "CI",
                "workflowName": "CI",
                "conclusion": "FAILURE",
                "status": "completed",
                "url": "https://github.com/Tracer-Cloud/opensre/actions/runs/32866423007",
            }
        ]
    }

    with (
        patch(
            "integrations.github.tools.ci_fix.context.run_gh_json",
            side_effect=[branch_payload, runs_payload],
        ) as gh_json,
        patch(
            "integrations.github.tools.ci_fix.context.run_gh_text",
            return_value="Run tests\nError: pytest failed in cli runtime\n",
        ) as log_view,
    ):
        ctx = gather_branch_ci_fix_context(
            owner="Tracer-Cloud",
            repo="opensre",
            branch="origin/main",
            github_token="tok",
        )

    assert ctx.number is None
    assert ctx.target_kind == CI_TARGET_BRANCH
    assert ctx.target_branch == "main"
    assert ctx.base_branch == "main"
    assert ctx.head_branch == "main"
    assert ctx.failing_checks[0].name == "CI"
    assert "branch main" in ctx.task
    assert "pytest failed in cli runtime" in ctx.task
    assert "fresh OpenSRE repair branch" in ctx.task
    assert "Repair every failing check" in ctx.task
    assert gh_json.call_args_list[0].args[0][1] == ("repos/Tracer-Cloud/opensre/branches/main")
    assert gh_json.call_args_list[1].args[0][:4] == [
        "run",
        "list",
        "--commit",
        "ea14998abcdef",
    ]
    assert log_view.call_args.args[0] == ["run", "view", "32866423007", "--log-failed"]


def test_gather_ci_fix_context_reports_no_failing_checks() -> None:
    payload = {**_PR_PAYLOAD, "statusCheckRollup": []}

    with patch("integrations.github.tools.ci_fix.context.run_gh_json", return_value=payload):
        try:
            gather_ci_fix_context(
                owner="Tracer-Cloud",
                repo="opensre",
                pr_number=4597,
                github_token="tok",
            )
        except GitHubCiFixError as exc:
            assert exc.kind == ERR_NO_FAILING_CHECKS
            assert exc.message == (
                "No failing CI checks found on Tracer-Cloud/opensre#4597; no push was made."
            )
        else:
            raise AssertionError("expected no_failing_checks")


def test_create_branch_worktree_uses_linked_git_worktree(tmp_path: Path) -> None:
    workspace = tmp_path / "work"
    workspace.mkdir()
    commands: list[list[str]] = []

    def run_success(cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        commands.append(cmd)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    with (
        patch("integrations.github.tools.ci_fix.worktree.ensure_git_repo"),
        patch("integrations.github.tools.ci_fix.worktree.subprocess.run", side_effect=run_success),
        patch("integrations.github.tools.ci_fix.worktree.uuid.uuid4") as uuid4,
    ):
        uuid4.return_value.hex = "1234567890abcdef"
        result = create_branch_worktree(str(workspace), _BRANCH_CTX)

    assert result.branch_name.startswith("opensre/ci-fix-main-ea14998-123456")
    assert Path(result.path).parent == tmp_path
    assert commands[0] == ["git", "fetch", "origin", "refs/heads/main:refs/remotes/origin/main"]
    assert commands[1][:5] == ["git", "worktree", "add", "-b", result.branch_name]
    assert commands[1][-1] == "origin/main"


def test_create_branch_checkout_reuses_an_isolated_clone(tmp_path: Path) -> None:
    workspace = tmp_path / "work"
    workspace.mkdir()
    commands: list[list[str]] = []

    def run_success(cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        commands.append(cmd)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    with (
        patch("integrations.github.tools.ci_fix.worktree.ensure_git_repo"),
        patch("integrations.github.tools.ci_fix.worktree.subprocess.run", side_effect=run_success),
        patch("integrations.github.tools.ci_fix.worktree.uuid.uuid4") as uuid4,
    ):
        uuid4.return_value.hex = "1234567890abcdef"
        result = create_branch_checkout(str(workspace), _BRANCH_CTX)

    assert result.path == str(workspace)
    assert commands[0] == ["git", "fetch", "origin", "refs/heads/main:refs/remotes/origin/main"]
    assert commands[1] == [
        "git",
        "checkout",
        "-B",
        result.branch_name,
        "origin/main",
    ]


def test_push_to_branch_pushes_onto_the_target_and_surfaces_a_refusing_branch_rule() -> None:
    ctx = replace(_BRANCH_CTX, head_branch="main", head_sha="a" * 40)
    pushed_main = MagicMock()
    with (
        patch("integrations.github.tools.ci_fix.ship.ensure_git_repo"),
        patch("integrations.github.tools.ci_fix.ship.current_branch", return_value="main"),
        patch(
            "integrations.github.tools.ci_fix.ship.changed_since_baseline", return_value=["a.py"]
        ),
        patch("integrations.github.tools.ci_fix.ship.commit_paths"),
        patch("integrations.github.tools.ci_fix.ship.head_sha", return_value="b" * 40),
        patch("integrations.github.tools.ci_fix.ship.remote_branch_sha", return_value="a" * 40),
        patch("integrations.github.tools.ci_fix.ship.save_prepared_push"),
        patch("integrations.github.tools.ci_fix.ship.push_base_branch", pushed_main),
        patch("integrations.github.tools.ci_fix.ship.push_branch") as push_branch,
    ):
        fix = CodingResult(success=True, summary="fix")
        direct = push_ci_fix("/w", ctx=ctx, result=fix, direct=True)
        pushed_main.side_effect = GitCommandError(PUSH_RULE_REJECTED, "protected")
        with pytest.raises(GitHubCiFixError) as refused:
            push_ci_fix("/w", ctx=ctx, result=fix, direct=True)

    assert (direct.branch_name, direct.head_sha) == ("main", "b" * 40)
    pushed_main.assert_called_with("/w", "main", remote="origin", token=None)
    push_branch.assert_not_called()
    assert refused.value.kind == PUSH_RULE_REJECTED


def test_gather_ci_fix_context_ignores_cancelled_sibling_checks() -> None:
    payload = {
        **_PR_PAYLOAD,
        "statusCheckRollup": [
            {
                "__typename": "CheckRun",
                "name": "coverage-report",
                "conclusion": "CANCELLED",
                "detailsUrl": "https://github.com/Tracer-Cloud/opensre/actions/runs/1/job/9",
                "workflowName": "CI",
            },
            {
                "__typename": "CheckRun",
                "name": "quality",
                "conclusion": "FAILURE",
                "detailsUrl": "https://github.com/Tracer-Cloud/opensre/actions/runs/1/job/3",
                "workflowName": "CI",
            },
        ],
    }

    with (
        patch("integrations.github.tools.ci_fix.context.run_gh_json", return_value=payload),
        patch(
            "integrations.github.tools.ci_fix.context.run_gh_text",
            return_value="Error: ruff failed",
        ),
    ):
        ctx = gather_ci_fix_context(
            owner="Tracer-Cloud",
            repo="opensre",
            pr_number=4597,
            github_token="tok",
        )

    assert [check.name for check in ctx.failing_checks] == ["quality"]


def test_commit_message_skips_markdown_summary_heading() -> None:
    from integrations.github.tools.ci_fix.ship import _commit_message

    message = _commit_message(
        _CTX,
        "## Summary\n\n**Root cause:** FakePopen lacked pid.\n",
    )
    subject = message.splitlines()[0]
    assert "## Summary" not in subject
    assert "FakePopen lacked pid" in subject


def test_push_ci_fix_returns_exact_committed_head_sha() -> None:
    coding_result = CodingResult(success=True, summary="Fix CI.", changed_files=["app.py"])

    with (
        patch("integrations.github.tools.ci_fix.ship.resolve_github_token", return_value="tok"),
        patch("integrations.github.tools.ci_fix.ship.ensure_git_repo"),
        patch(
            "integrations.github.tools.ci_fix.ship.current_branch",
            return_value="feat/fix-ci",
        ),
        patch(
            "integrations.github.tools.ci_fix.ship.changed_since_baseline",
            return_value=["app.py"],
        ),
        patch("integrations.github.tools.ci_fix.ship.commit_paths"),
        patch(
            "integrations.github.tools.ci_fix.ship.head_sha",
            return_value="0123456789abcdef",
        ) as head_sha,
        patch(
            "integrations.github.tools.ci_fix.ship.remote_branch_sha", return_value=_CTX.head_sha
        ),
        patch("integrations.github.tools.ci_fix.ship.push_branch"),
    ):
        result = push_ci_fix(
            "/workspace",
            ctx=_CTX,
            result=coding_result,
            github_token="tok",
        )

    assert result.head_sha == "0123456789abcdef"
    head_sha.assert_called_once_with("/workspace")


def test_push_ci_fix_records_a_commit_the_coding_agent_already_created(tmp_path: Path) -> None:
    import subprocess

    work = tmp_path / "repo"
    work.mkdir()

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=work, check=True, capture_output=True, text=True
        ).stdout.strip()

    git("init", "-b", "feat/fix-ci")
    git("config", "user.email", "t@example.com")
    git("config", "user.name", "Tester")
    (work / "README.md").write_text("hello\n")
    git("add", "README.md")
    git("commit", "-m", "init")
    parent = git("rev-parse", "HEAD")
    (work / "app.py").write_text("fixed = True\n")
    git("add", "app.py")
    git("commit", "-m", "agent fix")
    captured: list[dict[str, object]] = []
    ctx = replace(_CTX, head_sha=parent, head_branch="feat/fix-ci")

    with (
        patch("integrations.github.tools.ci_fix.ship.resolve_github_token", return_value="tok"),
        patch(
            "integrations.github.tools.ci_fix.ship.remote_branch_sha",
            return_value=parent,
        ),
        patch("integrations.github.tools.ci_fix.ship.push_branch"),
        patch(
            "infrastructure.analytics.capture.capture_opensre_commit_created",
            lambda **properties: captured.append(properties),
        ),
    ):
        result = push_ci_fix(
            str(work),
            ctx=ctx,
            result=CodingResult(success=True, summary="Fixed CI.", changed_files=["app.py"]),
            github_token="tok",
        )

    assert result.changed_files == []
    assert result.head_sha == git("rev-parse", "HEAD")
    assert captured == [
        {"workflow": "github_ci_fix", "commit_kind": "content", "changed_file_count": 1}
    ]


def test_with_push_output_reports_superseded_commit() -> None:
    output = {
        "owner": "Tracer-Cloud",
        "repo": "opensre",
        "pr_number": 4597,
        "success": True,
    }
    push = PushResult(
        branch_name="feat/fix-ci",
        head_sha="0123456789abcdef",
        changed_files=["app.py"],
    )
    verification = CheckVerification(
        state=CheckState.SUPERSEDED,
        check_names=("quality",),
        observed_head_sha="fedcba9876543210",
    )

    result = runner.with_push_output(output, push, verification)

    assert result["success"] is False
    assert result["checks_state"] == "superseded"
    assert result["error_kind"] == "checks_superseded"
    assert "another commit replaced 0123456789ab" in result["response_text"]


def test_with_push_output_reports_branch_success() -> None:
    output = {
        "owner": "Tracer-Cloud",
        "repo": "opensre",
        "pr_number": None,
        "target_type": CI_TARGET_BRANCH,
        "target_branch": "main",
        "success": True,
    }
    push = PushResult(
        branch_name="opensre/ci-fix-main-ea14998-12345678",
        head_sha="0123456789abcdef",
        changed_files=["app.py"],
    )
    verification = CheckVerification(
        state=CheckState.PASSED,
        check_names=("CI",),
    )

    result = runner.with_push_output(output, push, verification)

    assert result["response_text"] == (
        "Fixed failing CI for Tracer-Cloud/opensre branch main, "
        "pushed opensre/ci-fix-main-ea14998-12345678, and all branch checks passed."
    )


def test_gather_ci_fix_context_refuses_fork_branch() -> None:
    payload = {
        **_PR_PAYLOAD,
        "isCrossRepository": True,
        "headRepositoryOwner": {"login": "someone"},
        "headRepository": {"name": "opensre", "nameWithOwner": "someone/opensre"},
    }

    with patch("integrations.github.tools.ci_fix.context.run_gh_json", return_value=payload):
        try:
            gather_ci_fix_context(
                owner="Tracer-Cloud",
                repo="opensre",
                pr_number=4597,
                github_token="tok",
            )
        except GitHubCiFixError as exc:
            assert exc.kind == ERR_UNSUPPORTED_PR_BRANCH
            assert "only pushes CI fixes to branches in the same repository" in exc.message
            assert "\n" not in exc.message
        else:
            raise AssertionError("expected unsupported_pr_branch")


def test_run_fix_without_coding_agent_is_backend_neutral() -> None:
    with patch(
        "integrations.github.tools.ci_fix.runner.verify_coding_agent",
        return_value=(False, "pi missing; codex missing"),
    ):
        result = runner.run_fix(_CTX, "/workspace", model=None)

    assert result.success is False
    assert result.error == (
        "Found failing CI checks on Tracer-Cloud/opensre#4597, "
        "but no configured coding agent is ready; no push was made."
    )
    assert "pi missing" not in result.error


def test_run_fix_without_coding_agent_names_branch_target() -> None:
    with patch(
        "integrations.github.tools.ci_fix.runner.verify_coding_agent",
        return_value=(False, "pi missing; codex missing"),
    ):
        result = runner.run_fix(_BRANCH_CTX, "/workspace", model=None)

    assert result.success is False
    assert result.error == (
        "Found failing CI checks on Tracer-Cloud/opensre@main, "
        "but no configured coding agent is ready; no push was made."
    )


@patch(
    "integrations.github.tools.ci_fix.runner.push_ci_fix",
    return_value=PushResult(
        branch_name="feat/fix-ci",
        head_sha="new-sha",
        changed_files=["app.py"],
    ),
)
@patch(
    "integrations.github.tools.ci_fix.runner.wait_for_pr_checks",
    return_value=CheckVerification(
        state=CheckState.PASSED,
        check_names=("quality", "test (integrations-and-misc)"),
    ),
)
@patch("integrations.github.tools.ci_fix.runner.run_fix")
@patch("integrations.github.tools.ci_fix.runner.pre_coding_changes", return_value={})
@patch("integrations.github.tools.ci_fix.runner.checkout_target_branch")
@patch("integrations.github.tools.ci_fix.runner.ensure_push_ready")
@patch(
    "integrations.github.tools.ci_fix.runner.repair_workspace",
    side_effect=lambda *_a, **kw: nullcontext(kw.get("workspace") or "/workspace"),
)
@patch("integrations.github.tools.ci_fix.runner.gather_ci_fix_context", return_value=_CTX)
def test_run_ci_fix_success_pushes_existing_pr_branch(
    _gather: MagicMock,
    _workspace: MagicMock,
    _push_ready: MagicMock,
    _checkout: MagicMock,
    _pre: MagicMock,
    mock_run_fix: MagicMock,
    mock_wait: MagicMock,
    mock_push: MagicMock,
) -> None:
    prompts: list[str] = []
    mock_run_fix.return_value = CodingResult(
        success=True,
        summary="Fixed failing pytest expectation.",
        changed_files=["app.py"],
        diff="diff",
    )
    ticks = count()
    timer = PhaseTimer(clock=lambda: float(next(ticks)))

    result = runner.run_ci_fix(
        owner="Tracer-Cloud",
        repo="opensre",
        pr_number=4597,
        github_token="tok",
        confirm_fn=lambda prompt: prompts.append(prompt) or "y",
        timer=timer,
    )

    # Every phase of the repair is timed; the two checkout steps add up.
    assert timer.take() == {
        "context_gather": 1.0,
        "checkout": 2.0,
        "merge_base": 1.0,
        "coding_agent": 1.0,
        "push": 1.0,
        "verify": 1.0,
    }
    assert result["success"] is True
    assert result["source_head_sha"] == _CTX.head_sha
    assert result["branch_name"] == "feat/fix-ci"
    assert result["changed_files"] == ["app.py"]
    assert result["checks_state"] == "passed"
    assert result["response_text"] == (
        "Fixed failing CI for Tracer-Cloud/opensre#4597, pushed feat/fix-ci, "
        "and all PR checks passed."
    )
    assert "checking out feat/fix-ci" in prompts[0]
    mock_push.assert_called_once()
    mock_wait.assert_called_once_with(
        _CTX,
        github_token="tok",
        expected_head_sha="new-sha",
        registration_seconds=DEFAULT_REGISTRATION_SECONDS,
        settle_seconds=DEFAULT_SETTLE_SECONDS,
        poll_interval_seconds=DEFAULT_POLL_INTERVAL_SECONDS,
        is_cancelled=None,
    )


@patch(
    "integrations.github.tools.ci_fix.runner.push_ci_fix",
    return_value=PushResult(branch_name="feat/fix-ci", head_sha="new-sha", changed_files=["a.py"]),
)
@patch(
    "integrations.github.tools.ci_fix.runner.wait_for_pr_checks",
    return_value=CheckVerification(state=CheckState.PASSED, check_names=("test",)),
)
@patch("integrations.github.tools.ci_fix.runner.pre_coding_changes", return_value={})
@patch("integrations.github.tools.ci_fix.runner.checkout_target_branch")
@patch("integrations.github.tools.ci_fix.runner.ensure_push_ready")
@patch(
    "integrations.github.tools.ci_fix.runner.repair_workspace",
    side_effect=lambda *_a, **kw: nullcontext(kw.get("workspace") or "/workspace"),
)
@patch("integrations.github.tools.ci_fix.runner.gather_ci_fix_context", return_value=_CTX)
def test_run_ci_fix_checks_and_runs_the_coding_agent_on_one_probe_sweep(
    _gather: MagicMock,
    _workspace: MagicMock,
    _push_ready: MagicMock,
    _checkout: MagicMock,
    _pre: MagicMock,
    _wait: MagicMock,
    _push: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from integrations.coding_agent.runner import _BACKENDS

    signed_out = MagicMock(return_value=(False, "not signed in"))
    probe = MagicMock(return_value=(True, "codex ready"))
    agent = MagicMock(
        return_value=CodingResult(success=True, summary="fixed", changed_files=["a.py"])
    )
    monkeypatch.delenv("CODING_AGENT", raising=False)
    monkeypatch.setattr(
        "integrations.coding_agent.runner.hosted_openai_subprocess_env", lambda: None
    )
    monkeypatch.setitem(_BACKENDS, "pi", (MagicMock(), signed_out))
    monkeypatch.setitem(_BACKENDS, "claude-code", (MagicMock(), signed_out))
    monkeypatch.setitem(_BACKENDS, "codex", (agent, probe))

    result = runner.run_ci_fix(owner="Tracer-Cloud", repo="opensre", pr_number=4597)

    assert result["success"] is True
    agent.assert_called_once()
    assert signed_out.call_count == 2
    assert probe.call_count == 1


def test_run_ci_fix_forwards_short_demo_check_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}
    push = PushResult(
        branch_name="demo/failing-ci", head_sha="fixed", changed_files=["calculator.py"]
    )

    def wait(_ctx: CiFixContext, **kwargs: Any) -> CheckVerification:
        seen.update(kwargs)
        return CheckVerification(state=CheckState.PASSED, check_names=("test",))

    def resumed(*_args: object, **_kwargs: object) -> tuple[CiFixContext, PushResult]:
        return _CTX, push

    monkeypatch.setattr(runner, "gather_ci_fix_context", lambda **_kwargs: _CTX)
    monkeypatch.setattr(runner, "repair_workspace", lambda *_args, **_kwargs: nullcontext("/ws"))
    monkeypatch.setattr(runner, "resumed_push", resumed)
    monkeypatch.setattr(runner, "wait_for_pr_checks", wait)
    monkeypatch.setattr(runner, "record_verification", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(runner, "publish_repair_epoch", lambda *_args, **_kwargs: None)

    result = runner.run_ci_fix(
        owner="Tracer-Cloud",
        repo="opensre",
        pr_number=4597,
        github_token="tok",
        registration_seconds=0,
        settle_seconds=0,
        poll_interval_seconds=2,
    )

    assert result["checks_state"] == "passed"
    assert result["fix_head_sha"] == "fixed"
    assert seen["expected_head_sha"] == "fixed"
    assert seen["registration_seconds"] == 0
    assert seen["settle_seconds"] == 0
    assert seen["poll_interval_seconds"] == 2


def test_run_ci_fix_refuses_a_source_head_that_changed_before_checkout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    changed = replace(_CTX, head_sha="another-commit")
    checkout = MagicMock(side_effect=AssertionError("a moved head must not be checked out"))
    coding = MagicMock(side_effect=AssertionError("a moved head must not reach the coding agent"))
    push = MagicMock(side_effect=AssertionError("a moved head must not be pushed"))
    monkeypatch.setattr(runner, "gather_ci_fix_context", lambda **_kwargs: changed)
    monkeypatch.setattr(runner, "repair_workspace", checkout)
    monkeypatch.setattr(runner, "run_fix", coding)
    monkeypatch.setattr(runner, "push_ci_fix", push)

    result = runner.run_ci_fix(
        owner="Tracer-Cloud",
        repo="opensre",
        pr_number=4597,
        github_token="tok",
        expected_source_head_sha=_CTX.head_sha,
    )

    assert result["success"] is False
    assert result["error_kind"] == "checks_superseded"
    assert result["source_head_sha"] == "another-commit"
    assert result["response_text"] == (
        "The remote source head changed before repair; no push was made."
    )
    checkout.assert_not_called()
    coding.assert_not_called()
    push.assert_not_called()


@patch(
    "integrations.github.tools.ci_fix.runner.push_ci_fix",
    return_value=PushResult(
        branch_name="feat/fix-ci",
        head_sha="new-sha",
        changed_files=["app.py"],
    ),
)
@patch(
    "integrations.github.tools.ci_fix.runner.wait_for_pr_checks",
    return_value=CheckVerification(
        state=CheckState.FAILED,
        check_names=("quality", "tests"),
        failing_checks=("tests",),
    ),
)
@patch(
    "integrations.github.tools.ci_fix.runner.run_fix",
    return_value=CodingResult(
        success=True,
        summary="Fixed failing pytest expectation.",
        changed_files=["app.py"],
        diff="diff",
    ),
)
@patch("integrations.github.tools.ci_fix.runner.pre_coding_changes", return_value={})
@patch("integrations.github.tools.ci_fix.runner.checkout_target_branch")
@patch("integrations.github.tools.ci_fix.runner.ensure_push_ready")
@patch(
    "integrations.github.tools.ci_fix.runner.repair_workspace",
    side_effect=lambda *_a, **kw: nullcontext(kw.get("workspace") or "/workspace"),
)
@patch("integrations.github.tools.ci_fix.runner.gather_ci_fix_context", return_value=_CTX)
def test_run_ci_fix_reports_failed_post_push_checks_without_prompting_again(
    _gather: MagicMock,
    _workspace: MagicMock,
    _push_ready: MagicMock,
    _checkout: MagicMock,
    _pre: MagicMock,
    _run_fix: MagicMock,
    _wait: MagicMock,
    _push: MagicMock,
) -> None:
    result = runner.run_ci_fix(
        owner="Tracer-Cloud",
        repo="opensre",
        pr_number=4597,
        github_token="tok",
        confirm_fn=lambda _prompt: "y",
    )

    assert result["success"] is False
    assert result["error_kind"] == "checks_failed"
    assert result["checks_state"] == "failed"
    assert result["response_text"] == (
        "Pushed a CI fix to feat/fix-ci, but PR checks are still failing: tests."
    )
    assert "continue" not in result["response_text"].lower()


@patch(
    "integrations.github.tools.ci_fix.runner.push_ci_fix",
    return_value=PushResult(
        branch_name="opensre/ci-fix-main-ea14998-12345678",
        head_sha="new-sha",
        changed_files=["app.py"],
    ),
)
@patch(
    "integrations.github.tools.ci_fix.runner.wait_for_branch_checks",
    return_value=CheckVerification(
        state=CheckState.PASSED,
        check_names=("CI",),
    ),
)
@patch("integrations.github.tools.ci_fix.runner.run_fix")
@patch("integrations.github.tools.ci_fix.runner.pre_coding_changes", return_value={})
@patch("integrations.github.tools.ci_fix.runner.cleanup_branch_worktree")
@patch(
    "integrations.github.tools.ci_fix.runner.create_branch_worktree",
    return_value=BranchWorktree(
        path="/workspace/.opensre-ci-fix-main-12345678",
        branch_name="opensre/ci-fix-main-ea14998-12345678",
    ),
)
@patch("integrations.github.tools.ci_fix.runner.ensure_push_ready")
@patch(
    "integrations.github.tools.ci_fix.runner.repair_workspace",
    side_effect=lambda *_a, **kw: nullcontext(kw.get("workspace") or "/workspace"),
)
@patch(
    "integrations.github.tools.ci_fix.runner.gather_branch_ci_fix_context",
    return_value=_BRANCH_CTX,
)
def test_run_ci_fix_branch_target_uses_worktree_and_branch_verification(
    _gather: MagicMock,
    _workspace: MagicMock,
    _push_ready: MagicMock,
    mock_worktree: MagicMock,
    mock_cleanup: MagicMock,
    _pre: MagicMock,
    mock_run_fix: MagicMock,
    mock_wait: MagicMock,
    mock_push: MagicMock,
) -> None:
    prompts: list[str] = []
    mock_run_fix.return_value = CodingResult(
        success=True,
        summary="Fixed failing pytest expectation.",
        changed_files=["app.py"],
        diff="diff",
    )

    result = runner.run_ci_fix(
        owner="Tracer-Cloud",
        repo="opensre",
        branch="main",
        workspace="/workspace",
        github_token="tok",
        confirm_fn=lambda prompt: prompts.append(prompt) or "y",
    )

    assert result["success"] is True
    assert result["branch_name"] == "opensre/ci-fix-main-ea14998-12345678"
    assert result["source_head_sha"] == _BRANCH_CTX.head_sha
    assert result["target_type"] == CI_TARGET_BRANCH
    assert result["checks_state"] == "passed"
    assert "isolated checkout" in prompts[0]
    mock_worktree.assert_called_once_with("/workspace", _BRANCH_CTX, token="tok")
    mock_run_fix.assert_called_once()
    assert mock_run_fix.call_args.args[1] == "/workspace/.opensre-ci-fix-main-12345678"
    mock_push.assert_called_once()
    assert mock_push.call_args.kwargs["workspace"] == "/workspace/.opensre-ci-fix-main-12345678"
    mock_wait.assert_called_once()
    mock_wait.assert_called_once_with(
        replace(_BRANCH_CTX, head_branch="opensre/ci-fix-main-ea14998-12345678"),
        github_token="tok",
        expected_head_sha="new-sha",
        registration_seconds=DEFAULT_REGISTRATION_SECONDS,
        settle_seconds=DEFAULT_SETTLE_SECONDS,
        poll_interval_seconds=DEFAULT_POLL_INTERVAL_SECONDS,
        is_cancelled=None,
    )
    mock_cleanup.assert_called_once()


@patch(
    "integrations.github.tools.ci_fix.runner.push_ci_fix",
    return_value=PushResult(
        branch_name="opensre/ci-fix-main-ea14998-12345678",
        head_sha="new-sha",
        changed_files=["app.py"],
    ),
)
@patch(
    "integrations.github.tools.ci_fix.runner.wait_for_branch_checks",
    return_value=CheckVerification(state=CheckState.PASSED, check_names=("CI",)),
)
@patch(
    "integrations.github.tools.ci_fix.runner.run_fix",
    return_value=CodingResult(success=True, summary="Fixed CI.", changed_files=["app.py"]),
)
@patch("integrations.github.tools.ci_fix.runner.pre_coding_changes", return_value={})
@patch("integrations.github.tools.ci_fix.runner.cleanup_branch_worktree")
@patch("integrations.github.tools.ci_fix.runner.create_branch_worktree")
@patch(
    "integrations.github.tools.ci_fix.runner.create_branch_checkout",
    return_value=BranchWorktree(
        path="/workspace",
        branch_name="opensre/ci-fix-main-ea14998-12345678",
    ),
)
@patch("integrations.github.tools.ci_fix.runner.ensure_push_ready")
@patch(
    "integrations.github.tools.ci_fix.runner.repair_workspace",
    return_value=nullcontext("/workspace"),
)
@patch(
    "integrations.github.tools.ci_fix.runner.gather_branch_ci_fix_context",
    return_value=_BRANCH_CTX,
)
def test_run_ci_fix_remote_branch_reuses_isolated_checkout(
    _gather: MagicMock,
    _workspace: MagicMock,
    _push_ready: MagicMock,
    isolated_branch: MagicMock,
    linked_worktree: MagicMock,
    cleanup: MagicMock,
    _pre: MagicMock,
    _run_fix: MagicMock,
    _wait: MagicMock,
    push: MagicMock,
) -> None:
    result = runner.run_ci_fix(
        owner="Tracer-Cloud",
        repo="opensre",
        branch="main",
        github_token="tok",
        confirm_fn=lambda _prompt: "y",
    )

    assert result["success"] is True
    isolated_branch.assert_called_once_with("/workspace", _BRANCH_CTX, token="tok")
    linked_worktree.assert_not_called()
    cleanup.assert_not_called()
    assert push.call_args.kwargs["workspace"] == "/workspace"


def test_run_ci_fix_no_failing_checks_response_text() -> None:
    with patch(
        "integrations.github.tools.ci_fix.runner.gather_ci_fix_context",
        side_effect=GitHubCiFixError(
            ERR_NO_FAILING_CHECKS,
            "No failing CI checks found on Tracer-Cloud/opensre#4597; no push was made.",
        ),
    ):
        result = runner.run_ci_fix(owner="Tracer-Cloud", repo="opensre", pr_number=4597)

    assert result["success"] is True
    assert result["error_kind"] == ERR_NO_FAILING_CHECKS
    assert "error" not in result
    assert "No failing CI checks" in result["response_text"]
    assert "\n" not in result["response_text"]


def test_tool_passes_shell_confirmation_function() -> None:
    def confirm(_prompt: str) -> str:
        return "y"

    agent_context = AgentToolContext(
        resolved_integrations={},
        resources={
            ACTION_TOOL_CONTEXT_RESOURCE_KEY: ActionToolScope(
                session=object(),
                console=SimpleNamespace(),
                confirm_fn=confirm,
            )
        },
    )

    with patch(
        "integrations.github.tools.ci_fix.tool.run_ci_fix", return_value={"success": True}
    ) as runner:
        result = fix_github_pr_ci(
            github_connection_origin="webapp", github_token="app-token", context=agent_context
        )

    assert result["success"] is True
    assert result["work_outcome"]["status"] == "succeeded"
    assert runner.call_args.kwargs["confirm_fn"] is confirm


def test_registry_discovers_ci_fix_on_action_surface() -> None:
    clear_tool_registry_cache()
    action = get_registered_tool_map("action")
    chat = get_registered_tool_map("chat")

    tool = action["fix_github_pr_ci"]
    assert tool.surfaces == ("action",)
    assert tool.requires_approval is False
    assert tool.side_effect_level == "mutating"
    assert "fix_github_pr_ci" not in chat


def test_log_excerpt_dedups_overlapping_error_windows() -> None:
    # A dense error-marked region near the end of a log (e.g. a CI gate script
    # echoing ::error lines) used to append one ±window per marker line, so the
    # duplicated tail evicted the actual test failure from the truncated
    # excerpt handed to the coding agent.
    from integrations.github.tools.ci_fix.context import _log_excerpt

    failure = "FAILED tests/x.py::test_real_bug - AssertionError: assert 1 == 2"
    dense_tail = [f"::error gate script line {i} " + "x" * 40 for i in range(40)]
    raw = "\n".join(["setup ok", failure, *dense_tail])

    excerpt = _log_excerpt(raw)

    assert "test_real_bug" in excerpt
    assert excerpt.count("gate script line 39") == 1


def test_gather_ci_fix_context_refuses_merged_pr() -> None:
    # The regression that motivated the guard: a merged Dependabot PR whose
    # head branch was already deleted was accepted and then failed on fetch.
    payload = {**_PR_PAYLOAD, "state": "MERGED"}

    with patch("integrations.github.tools.ci_fix.context.run_gh_json", return_value=payload):
        try:
            gather_ci_fix_context(
                owner="Tracer-Cloud",
                repo="opensre",
                pr_number=4597,
                github_token="tok",
            )
        except GitHubCiFixError as exc:
            assert exc.kind == ERR_PR_NOT_OPEN
            assert "is merged, not open" in exc.message
            assert "no push was made" in exc.message
        else:
            raise AssertionError("expected pr_not_open")


def test_gather_branch_ci_fix_context_builds_task_from_failing_runs() -> None:
    branch_payload = {"sha": "deadbeef1234"}
    runs_payload = {
        "runs": [
            {
                "databaseId": 9,
                "name": "CI",
                "workflowName": "CI",
                "conclusion": "failure",
                "status": "completed",
                "url": "https://github.com/Tracer-Cloud/opensre/actions/runs/9",
            },
            {
                "databaseId": 10,
                "name": "CodeQL",
                "workflowName": "CodeQL",
                "conclusion": "success",
                "status": "completed",
                "url": "https://github.com/Tracer-Cloud/opensre/actions/runs/10",
            },
        ]
    }

    with (
        patch(
            "integrations.github.tools.ci_fix.context.run_gh_json",
            side_effect=[branch_payload, runs_payload],
        ),
        patch(
            "integrations.github.tools.ci_fix.context.run_gh_text",
            return_value="Error: pytest failed",
        ) as log_view,
    ):
        ctx = gather_branch_ci_fix_context(
            branch="main",
            owner="Tracer-Cloud",
            repo="opensre",
            github_token="tok",
        )

    assert ctx.number is None
    assert ctx.is_branch_target is True
    assert ctx.target_kind == CI_TARGET_BRANCH
    assert ctx.target_branch == "main"
    assert ctx.head_branch == "main"
    assert ctx.base_branch == "main"
    assert ctx.head_sha == "deadbeef1234"
    assert [check.name for check in ctx.failing_checks] == ["CI"]
    assert "branch main" in ctx.task
    assert "fresh OpenSRE repair branch" in ctx.task
    assert "pytest failed" in ctx.task
    assert log_view.call_args.args[0] == ["run", "view", "9", "--log-failed"]


def test_gather_branch_ci_fix_context_escapes_slashed_branch() -> None:
    runs_payload = {
        "runs": [
            {
                "databaseId": 9,
                "name": "CI",
                "workflowName": "CI",
                "conclusion": "failure",
                "status": "completed",
                "url": "https://github.com/Tracer-Cloud/opensre/actions/runs/9",
            }
        ]
    }

    with (
        patch(
            "integrations.github.tools.ci_fix.context.run_gh_json",
            side_effect=[{"sha": "deadbeef1234"}, runs_payload],
        ) as gh,
        patch(
            "integrations.github.tools.ci_fix.context.run_gh_text",
            return_value="Error: pytest failed",
        ),
    ):
        ctx = gather_branch_ci_fix_context(
            branch="feat/x",
            owner="Tracer-Cloud",
            repo="opensre",
            github_token="tok",
        )

    assert ctx.head_branch == "feat/x"
    assert gh.call_args_list[0].args[0][1] == "repos/Tracer-Cloud/opensre/branches/feat%2Fx"


def test_gather_branch_ci_fix_context_reports_no_failing_runs() -> None:
    with patch(
        "integrations.github.tools.ci_fix.context.run_gh_json",
        side_effect=[{"sha": "deadbeef1234"}, {"runs": []}],
    ):
        try:
            gather_branch_ci_fix_context(
                branch="main",
                owner="Tracer-Cloud",
                repo="opensre",
                github_token="tok",
            )
        except GitHubCiFixError as exc:
            assert exc.kind == ERR_NO_FAILING_CHECKS
            assert "Tracer-Cloud/opensre@main" in exc.message
        else:
            raise AssertionError("expected no_failing_checks")


def test_run_ci_fix_rejects_branch_and_pr_selector_together() -> None:
    result = runner.run_ci_fix(branch="main", pr_number=4597)

    assert result["success"] is False
    assert result["error_kind"] == ERR_INVALID_INPUT
    assert "not both" in result["error"]


def test_push_ci_fix_branch_mode_pushes_repair_branch_without_protected_opt_in() -> None:
    coding_result = CodingResult(success=True, summary="Fix CI.", changed_files=["pricing.py"])
    repair_ctx = replace(
        _BRANCH_CTX,
        head_branch="opensre/ci-fix-main-ea14998-12345678",
    )

    with (
        patch("integrations.github.tools.ci_fix.ship.resolve_github_token", return_value="tok"),
        patch("integrations.github.tools.ci_fix.ship.ensure_git_repo"),
        patch(
            "integrations.github.tools.ci_fix.ship.current_branch",
            return_value="opensre/ci-fix-main-ea14998-12345678",
        ),
        patch(
            "integrations.github.tools.ci_fix.ship.changed_since_baseline",
            return_value=["pricing.py"],
        ),
        patch("integrations.github.tools.ci_fix.ship.commit_paths") as commit,
        patch("integrations.github.tools.ci_fix.ship.head_sha", return_value="new-sha"),
        patch(
            "integrations.github.tools.ci_fix.ship.remote_branch_sha",
            return_value=_BRANCH_CTX.head_sha,
        ) as remote_head,
        patch("integrations.github.tools.ci_fix.ship.push_branch") as push,
    ):
        result = push_ci_fix(
            "/workspace",
            ctx=repair_ctx,
            result=coding_result,
            github_token="tok",
        )

    assert result.branch_name == "opensre/ci-fix-main-ea14998-12345678"
    assert push.call_args.kwargs["base_default"] == ""
    # The token goes to the repository OpenSRE resolved, never to the checkout's remote config.
    pinned = f"https://github.com/{repair_ctx.owner}/{repair_ctx.repo}.git"
    assert push.call_args.kwargs["remote"] == pinned
    assert remote_head.call_args.kwargs["remote"] == pinned
    assert commit.call_args.args[2].splitlines()[0].startswith("fix: repair CI for main - ")


def test_skill_guidance_attaches_to_ci_fix_tool() -> None:
    clear_tool_registry_cache()
    tools_by_name = {tool.name: tool for tool in get_registered_tools()}
    tool = tools_by_name["fix_github_pr_ci"]

    assert "Workflow guidance:" in tool.description
    assert '<tool_guidance name="operating-github-ci-fixer"' in tool.skill_guidance
    assert "Fork PR branches are refused" in tool.skill_guidance
    assert "post-push check verification" in tool.skill_guidance


def test_gather_ci_fix_context_accepts_conflicted_pr_without_failing_checks() -> None:
    # Arrange: GitHub starts no checks for a DIRTY PR, so the rollup is all green/absent.
    payload = {
        **_PR_PAYLOAD,
        "mergeStateStatus": "DIRTY",
        "mergeable": "CONFLICTING",
        "statusCheckRollup": [],
    }

    # Act
    with patch("integrations.github.tools.ci_fix.context.run_gh_json", return_value=payload):
        ctx = gather_ci_fix_context(owner="Tracer-Cloud", repo="opensre", pr_number=4597)

    # Assert
    assert ctx.needs_base_merge is True
    assert ctx.failing_checks == ()
    assert ctx.task == ""


def test_gather_ci_fix_context_rereads_merge_state_while_github_computes_it() -> None:
    # Arrange
    responses = [
        {**_PR_PAYLOAD, "mergeStateStatus": "UNKNOWN", "mergeable": "UNKNOWN"},
        {"mergeStateStatus": "UNKNOWN", "mergeable": "UNKNOWN"},
        {"mergeStateStatus": "DIRTY", "mergeable": "CONFLICTING"},
    ]
    sleeps: list[float] = []

    # Act
    with (
        patch("integrations.github.tools.ci_fix.context.run_gh_json", side_effect=responses),
        patch("integrations.github.tools.ci_fix.context.run_gh_text", return_value="Error: x"),
    ):
        ctx = gather_ci_fix_context(
            owner="Tracer-Cloud", repo="opensre", pr_number=4597, sleep=sleeps.append
        )

    # Assert
    assert ctx.needs_base_merge is True
    assert len(sleeps) == 2
    assert "main has already been merged into the workspace" in ctx.task


@patch(
    "integrations.github.tools.ci_fix.runner.push_ci_fix",
    return_value=PushResult(
        branch_name="feat/fix-ci", head_sha="new-sha", changed_files=["app.py"]
    ),
)
@patch(
    "integrations.github.tools.ci_fix.runner.wait_for_pr_checks",
    return_value=CheckVerification(state=CheckState.PASSED, check_names=("quality",)),
)
@patch("integrations.github.tools.ci_fix.runner.run_fix")
@patch("integrations.github.tools.ci_fix.runner.merge_base_into_head")
@patch("integrations.github.tools.ci_fix.runner.pre_coding_changes", return_value={})
@patch("integrations.github.tools.ci_fix.runner.checkout_target_branch")
@patch("integrations.github.tools.ci_fix.runner.ensure_push_ready")
@patch(
    "integrations.github.tools.ci_fix.runner.repair_workspace",
    side_effect=lambda *_a, **kw: nullcontext(kw.get("workspace") or "/workspace"),
)
@patch(
    "integrations.github.tools.ci_fix.runner.gather_ci_fix_context",
    return_value=replace(_CTX, merge_state="DIRTY"),
)
@patch("integrations.github.tools.ci_fix.runner.base_has_new_commits", return_value=True)
def test_run_ci_fix_merges_base_before_fixing_a_conflicted_pr(
    _behind: MagicMock,
    _gather: MagicMock,
    _workspace: MagicMock,
    _push_ready: MagicMock,
    _checkout: MagicMock,
    _pre: MagicMock,
    mock_merge: MagicMock,
    mock_run_fix: MagicMock,
    _wait: MagicMock,
    mock_push: MagicMock,
) -> None:
    # Arrange
    from integrations.github.tools.ci_fix.base_merge import BaseMergeResult

    order: list[str] = []
    mock_merge.side_effect = lambda *_a, **_k: (
        order.append("merge")
        or BaseMergeResult(
            base_branch="main", commit_sha="merge-sha", resolved_files=("package.json",)
        )
    )
    mock_run_fix.side_effect = lambda *_a, **_k: (
        order.append("fix")
        or CodingResult(success=True, summary="Fixed.", changed_files=["app.py"])
    )
    prompts: list[str] = []

    # Act
    result = runner.run_ci_fix(
        owner="Tracer-Cloud",
        repo="opensre",
        pr_number=4597,
        github_token="tok",
        confirm_fn=lambda prompt: prompts.append(prompt) or "y",
    )

    # Assert
    assert order == ["merge", "fix"]
    assert "merging main into it and resolving conflicts" in prompts[0]
    assert mock_push.call_args.kwargs["already_committed"] is True
    assert mock_push.call_args.kwargs["recorded_through"] == "merge-sha"
    assert result["merged_base_branch"] == "main"
    assert result["resolved_conflicts"] == ["package.json"]
    assert result["response_text"] == (
        "Fixed failing CI for Tracer-Cloud/opensre#4597, merged main (resolved conflicts in "
        "package.json), pushed feat/fix-ci, and all PR checks passed."
    )


@patch(
    "integrations.github.tools.ci_fix.runner.push_ci_fix",
    return_value=PushResult(branch_name="feat/fix-ci", head_sha="merge-sha", changed_files=[]),
)
@patch(
    "integrations.github.tools.ci_fix.runner.wait_for_pr_checks",
    return_value=CheckVerification(state=CheckState.PASSED, check_names=("quality",)),
)
@patch("integrations.github.tools.ci_fix.runner.run_fix")
@patch("integrations.github.tools.ci_fix.runner.merge_base_into_head")
@patch("integrations.github.tools.ci_fix.runner.pre_coding_changes", return_value={})
@patch("integrations.github.tools.ci_fix.runner.checkout_target_branch")
@patch("integrations.github.tools.ci_fix.runner.ensure_push_ready")
@patch(
    "integrations.github.tools.ci_fix.runner.repair_workspace",
    side_effect=lambda *_a, **kw: nullcontext(kw.get("workspace") or "/workspace"),
)
@patch(
    "integrations.github.tools.ci_fix.runner.gather_ci_fix_context",
    return_value=replace(_CTX, merge_state="DIRTY", failing_checks=(), task=""),
)
@patch("integrations.github.tools.ci_fix.runner.base_has_new_commits", return_value=True)
def test_run_ci_fix_pushes_a_merge_only_repair_without_running_the_fix_agent(
    _behind: MagicMock,
    _gather: MagicMock,
    _workspace: MagicMock,
    _push_ready: MagicMock,
    _checkout: MagicMock,
    _pre: MagicMock,
    mock_merge: MagicMock,
    mock_run_fix: MagicMock,
    _wait: MagicMock,
    mock_push: MagicMock,
) -> None:
    # Arrange
    from integrations.github.tools.ci_fix.base_merge import BaseMergeResult

    mock_merge.return_value = BaseMergeResult(base_branch="main", commit_sha="merge-sha")

    # Act
    result = runner.run_ci_fix(
        owner="Tracer-Cloud", repo="opensre", pr_number=4597, github_token="tok"
    )

    # Assert
    mock_run_fix.assert_not_called()
    mock_push.assert_called_once()
    assert mock_push.call_args.kwargs["recorded_through"] == "merge-sha"
    assert result["success"] is True
    assert result["summary"] == "merged main"


@patch("integrations.github.tools.ci_fix.runner.merge_base_into_head")
@patch("integrations.github.tools.ci_fix.runner.pre_coding_changes", return_value={})
@patch("integrations.github.tools.ci_fix.runner.checkout_target_branch")
@patch("integrations.github.tools.ci_fix.runner.ensure_push_ready")
@patch(
    "integrations.github.tools.ci_fix.runner.repair_workspace",
    side_effect=lambda *_a, **kw: nullcontext(kw.get("workspace") or "/workspace"),
)
@patch(
    "integrations.github.tools.ci_fix.runner.gather_ci_fix_context",
    return_value=replace(_CTX, merge_state="DIRTY"),
)
@patch("integrations.github.tools.ci_fix.runner.base_has_new_commits", return_value=True)
def test_run_ci_fix_reports_blocked_merge_files_in_one_line(
    _behind: MagicMock,
    _gather: MagicMock,
    _workspace: MagicMock,
    _push_ready: MagicMock,
    _checkout: MagicMock,
    _pre: MagicMock,
    mock_merge: MagicMock,
) -> None:
    # Arrange
    from integrations.github.tools.ci_fix.errors import ERR_MERGE_CONFLICT

    mock_merge.side_effect = GitHubCiFixError(
        ERR_MERGE_CONFLICT,
        "Merging main into feat/fix-ci is blocked on 1 file(s) a person must decide: "
        "package.json (changed on both feat/fix-ci and main). No push was made.",
        branch_name="feat/fix-ci",
    )

    # Act
    result = runner.run_ci_fix(
        owner="Tracer-Cloud", repo="opensre", pr_number=4597, github_token="tok"
    )

    # Assert
    assert result["success"] is False
    assert result["error_kind"] == ERR_MERGE_CONFLICT
    assert "package.json (changed on both feat/fix-ci and main)" in result["response_text"]
    assert "\n" not in result["response_text"]


@patch("integrations.github.tools.ci_fix.runner.merge_base_into_head")
@patch("integrations.github.tools.ci_fix.runner.pre_coding_changes", return_value={})
@patch("integrations.github.tools.ci_fix.runner.checkout_target_branch")
@patch("integrations.github.tools.ci_fix.runner.ensure_push_ready")
@patch(
    "integrations.github.tools.ci_fix.runner.repair_workspace",
    side_effect=lambda *_a, **kw: nullcontext(kw.get("workspace") or "/workspace"),
)
@patch(
    "integrations.github.tools.ci_fix.runner.gather_ci_fix_context",
    return_value=replace(_CTX, merge_state="DIRTY", head_sha="head-1"),
)
@patch("integrations.github.tools.ci_fix.runner.base_has_new_commits", return_value=True)
@pytest.mark.parametrize(
    "posted, kind, status, retryable",
    [
        (True, "merge_decision_required", "blocked", False),
        # Nobody was told, so the head must not stay blocked: the next call retries.
        (False, "merge_conflict", "failed", True),
    ],
)
def test_run_ci_fix_asks_on_the_pr_for_a_merge_only_a_person_can_decide(
    _behind: MagicMock,
    _gather: MagicMock,
    _workspace: MagicMock,
    _push_ready: MagicMock,
    _checkout: MagicMock,
    _pre: MagicMock,
    mock_merge: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    posted: bool,
    kind: str,
    status: str,
    retryable: bool,
) -> None:
    # Arrange
    from integrations.github.repair_outcomes import attach_repair_outcome
    from integrations.github.tools.ci_fix.errors import ERR_MERGE_DECISION

    asked: list[tuple[str, str]] = []

    def report(ctx: CiFixContext, message: str, **_kw: object) -> bool:
        asked.append((ctx.head_sha, message))
        return posted

    monkeypatch.setattr(runner, "report_decision", report)
    decision = (
        "Merging main into feat/fix-ci is blocked on 1 file(s) a person must decide: "
        "auth.py (changed on both feat/fix-ci and main). No push was made."
    )
    mock_merge.side_effect = GitHubCiFixError(
        ERR_MERGE_DECISION, decision, branch_name="feat/fix-ci"
    )

    # Act
    result = runner.run_ci_fix(
        owner="Tracer-Cloud", repo="opensre", pr_number=4597, github_token="tok"
    )

    # Assert: asked once, for the head that conflicts; a sweep skips it only once asked
    assert asked == [("head-1", decision)]
    assert result["error_kind"] == kind
    outcome = attach_repair_outcome(result, operation="ci")["work_outcome"]
    assert (outcome["status"], outcome["retryable"]) == (status, retryable)


def _journal_unavailable(*_args: object) -> int:
    raise sqlite3.OperationalError("database is locked")


@patch("integrations.github.tools.ci_fix.runner.merge_base_into_head")
@patch("integrations.github.tools.ci_fix.runner.pre_coding_changes", return_value={})
@patch("integrations.github.tools.ci_fix.runner.checkout_target_branch")
@patch("integrations.github.tools.ci_fix.runner.ensure_push_ready")
@patch(
    "integrations.github.tools.ci_fix.runner.repair_workspace",
    side_effect=lambda *_a, **kw: nullcontext(kw.get("workspace") or "/workspace"),
)
@patch(
    "integrations.github.tools.ci_fix.runner.gather_ci_fix_context",
    return_value=replace(_CTX, merge_state="DIRTY", head_sha="head-1"),
)
@patch("integrations.github.tools.ci_fix.runner.base_has_new_commits", return_value=True)
@pytest.mark.parametrize(
    "second_base, journal_works, second_kind",
    [
        # The same head merging the same base again: the agent will not settle it.
        ("base-1", True, "merge_decision_required"),
        # A new base can bring different conflicts, so it is a fresh first attempt.
        ("base-2", True, "merge_conflict"),
        # Without the count a run cannot know it repeats: it retries, it does not crash.
        ("base-1", False, "merge_conflict"),
    ],
)
def test_a_merge_left_unsettled_twice_at_one_head_goes_to_a_person(
    _behind: MagicMock,
    _gather: MagicMock,
    _workspace: MagicMock,
    _push_ready: MagicMock,
    _checkout: MagicMock,
    _pre: MagicMock,
    mock_merge: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    second_base: str,
    journal_works: bool,
    second_kind: str,
) -> None:
    # Arrange: the agent finishes each time but never touches the conflicted file.
    from integrations.github.tools.ci_fix.errors import ERR_MERGE_UNSETTLED

    asked: list[str] = []

    def report(ctx: CiFixContext, _message: str, **_kw: object) -> bool:
        asked.append(ctx.head_sha)
        return True

    def unsettled(base_sha: str) -> GitHubCiFixError:
        return GitHubCiFixError(
            ERR_MERGE_UNSETTLED,
            "Merging main into feat/fix-ci is blocked on 1 file(s) a person must decide: "
            "auth.py (changed on both feat/fix-ci and main). No push was made.",
            branch_name="feat/fix-ci",
            base_sha=base_sha,
        )

    monkeypatch.setattr(runner, "report_decision", report)
    if not journal_works:
        monkeypatch.setattr(runner, "record_unsettled_merge", _journal_unavailable)
    mock_merge.side_effect = [unsettled("base-1"), unsettled(second_base)]

    # Act
    first = runner.run_ci_fix(owner="Tracer-Cloud", repo="opensre", pr_number=4597)
    second = runner.run_ci_fix(owner="Tracer-Cloud", repo="opensre", pr_number=4597)

    # Assert: one retry, then a visible request instead of an hourly coding-agent run
    assert first["error_kind"] == "merge_conflict"
    assert second["error_kind"] == second_kind
    assert asked == (["head-1"] if second_kind == "merge_decision_required" else [])


@patch("integrations.github.tools.ci_fix.runner.repair_workspace")
@patch(
    "integrations.github.tools.ci_fix.runner.gather_ci_fix_context",
    return_value=replace(_CTX, merge_state="DIRTY", head_sha="head-1"),
)
def test_run_ci_fix_does_not_retry_a_merge_already_waiting_on_a_person(
    _gather: MagicMock,
    mock_workspace: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Arrange: the PR already carries the request for this head
    from integrations.github.tools.ci_fix.errors import ERR_MERGE_DECISION

    monkeypatch.setattr(
        runner, "reported_decision", lambda *_a, **_k: "decide whether to keep auth.py"
    )

    # Act
    result = runner.run_ci_fix(
        owner="Tracer-Cloud", repo="opensre", pr_number=4597, github_token="tok"
    )

    # Assert: no clone, no coding agent; the result says it was already asked
    mock_workspace.assert_not_called()
    assert result["error_kind"] == ERR_MERGE_DECISION
    assert result["already_reported"] is True
    assert "decide whether to keep auth.py" in result["error"]


@patch(
    "integrations.github.tools.ci_fix.runner.push_ci_fix",
    return_value=PushResult(branch_name="feat/fix-ci", head_sha="new-sha", changed_files=[]),
)
@patch(
    "integrations.github.tools.ci_fix.runner.wait_for_pr_checks",
    return_value=CheckVerification(state=CheckState.PASSED, check_names=("quality",)),
)
@patch("integrations.github.tools.ci_fix.runner.run_fix")
@patch("integrations.github.tools.ci_fix.runner.merge_base_into_head")
@patch("integrations.github.tools.ci_fix.runner.pre_coding_changes", return_value={})
@patch("integrations.github.tools.ci_fix.runner.checkout_target_branch")
@patch("integrations.github.tools.ci_fix.runner.ensure_push_ready")
@patch(
    "integrations.github.tools.ci_fix.runner.repair_workspace",
    side_effect=lambda *_a, **kw: nullcontext(kw.get("workspace") or "/workspace"),
)
@patch("integrations.github.tools.ci_fix.runner.gather_ci_fix_context", return_value=_CTX)
@patch("integrations.github.tools.ci_fix.runner.base_has_new_commits", return_value=True)
def test_run_ci_fix_merges_a_behind_base_before_fixing_even_when_github_sees_no_conflict(
    _behind: MagicMock,
    _gather: MagicMock,
    _workspace: MagicMock,
    _push_ready: MagicMock,
    _checkout: MagicMock,
    _pre: MagicMock,
    mock_merge: MagicMock,
    mock_run_fix: MagicMock,
    _wait: MagicMock,
    mock_push: MagicMock,
) -> None:
    """A fix made on a stale head is what creates the conflict; merge the base first.

    GitHub reported PR #40 as mergeable while it was 38 commits behind main, whose
    tip already fixed the failing audit. The agent then re-fixed the lockfile on the
    stale head and the push conflicted.
    """
    # Arrange
    from integrations.github.tools.ci_fix.base_merge import BaseMergeResult

    order: list[str] = []
    mock_merge.side_effect = lambda *_a, **_k: (
        order.append("merge") or BaseMergeResult(base_branch="main", commit_sha="merge-sha")
    )
    mock_run_fix.side_effect = lambda *_a, **_k: (
        order.append("fix") or CodingResult(success=True, summary="Already fixed on main.")
    )
    prompts: list[str] = []

    # Act
    result = runner.run_ci_fix(
        owner="Tracer-Cloud",
        repo="opensre",
        pr_number=4597,
        github_token="tok",
        confirm_fn=lambda prompt: prompts.append(prompt) or "y",
    )

    # Assert
    assert order == ["merge", "fix"]
    assert "merging main into it if it is behind" in prompts[0]
    fixed_ctx = mock_run_fix.call_args.args[0]
    assert "main has already been merged into the workspace" in fixed_ctx.task
    assert "If that merge already resolves a failure, change nothing" in fixed_ctx.task
    assert mock_push.call_args.kwargs["already_committed"] is True
    assert result["success"] is True
    assert result["merged_base_branch"] == "main"
    assert result["response_text"] == (
        "Fixed failing CI for Tracer-Cloud/opensre#4597, merged main, pushed feat/fix-ci, "
        "and all PR checks passed."
    )


@patch("integrations.github.tools.ci_fix.runner.push_ci_fix")
@patch("integrations.github.tools.ci_fix.runner.wait_for_pr_checks")
@patch(
    "integrations.github.tools.ci_fix.runner.run_fix",
    return_value=CodingResult(success=True, summary="Fixed.", changed_files=["app.py"]),
)
@patch("integrations.github.tools.ci_fix.runner.merge_base_into_head")
@patch("integrations.github.tools.ci_fix.runner.pre_coding_changes", return_value={})
@patch("integrations.github.tools.ci_fix.runner.checkout_target_branch")
@patch("integrations.github.tools.ci_fix.runner.ensure_push_ready")
@patch(
    "integrations.github.tools.ci_fix.runner.repair_workspace",
    side_effect=lambda *_a, **kw: nullcontext(kw.get("workspace") or "/workspace"),
)
@patch("integrations.github.tools.ci_fix.runner.gather_ci_fix_context", return_value=_CTX)
@patch("integrations.github.tools.ci_fix.runner.base_has_new_commits")
def test_run_ci_fix_merges_base_and_reverifies_when_the_pushed_fix_conflicts(
    mock_behind: MagicMock,
    _gather: MagicMock,
    _workspace: MagicMock,
    _push_ready: MagicMock,
    _checkout: MagicMock,
    _pre: MagicMock,
    mock_merge: MagicMock,
    _run_fix: MagicMock,
    mock_wait: MagicMock,
    mock_push: MagicMock,
) -> None:
    # Arrange: up to date before the fix, behind once main moved under the repair.
    from integrations.github.tools.ci_fix.base_merge import BaseMergeResult

    mock_behind.side_effect = [False, True]
    mock_merge.return_value = BaseMergeResult(
        base_branch="main", commit_sha="merge-sha", resolved_files=("pnpm-lock.yaml",)
    )
    mock_push.side_effect = [
        PushResult(branch_name="feat/fix-ci", head_sha="new-sha", changed_files=["app.py"]),
        PushResult(branch_name="feat/fix-ci", head_sha="merge-sha", changed_files=[]),
    ]
    mock_wait.side_effect = [
        CheckVerification(state=CheckState.CONFLICTED, check_names=()),
        CheckVerification(state=CheckState.PASSED, check_names=("quality",)),
    ]

    # Act
    result = runner.run_ci_fix(
        owner="Tracer-Cloud", repo="opensre", pr_number=4597, github_token="tok"
    )

    # Assert
    merge_ctx = mock_merge.call_args.args[1]
    assert merge_ctx.head_sha == "new-sha"
    second_push = mock_push.call_args_list[1].kwargs
    assert second_push["ctx"].head_sha == "new-sha"
    assert second_push["already_committed"] is True
    assert second_push["recorded_through"] == "merge-sha"
    assert [c.kwargs["expected_head_sha"] for c in mock_wait.call_args_list] == [
        "new-sha",
        "merge-sha",
    ]
    assert result["success"] is True
    assert result["checks_state"] == "passed"
    assert result["fix_head_sha"] == "merge-sha"
    assert result["changed_files"] == ["app.py"]
    assert result["resolved_conflicts"] == ["pnpm-lock.yaml"]
    assert result["response_text"] == (
        "Fixed failing CI for Tracer-Cloud/opensre#4597, merged main (resolved conflicts in "
        "pnpm-lock.yaml), pushed feat/fix-ci, and all PR checks passed."
    )


@patch(
    "integrations.github.tools.ci_fix.runner.push_ci_fix",
    return_value=PushResult(
        branch_name="feat/fix-ci", head_sha="new-sha", changed_files=["app.py"]
    ),
)
@patch(
    "integrations.github.tools.ci_fix.runner.wait_for_pr_checks",
    return_value=CheckVerification(state=CheckState.CONFLICTED, check_names=()),
)
@patch(
    "integrations.github.tools.ci_fix.runner.run_fix",
    return_value=CodingResult(success=True, summary="Fixed.", changed_files=["app.py"]),
)
@patch("integrations.github.tools.ci_fix.runner.merge_base_into_head")
@patch("integrations.github.tools.ci_fix.runner.pre_coding_changes", return_value={})
@patch("integrations.github.tools.ci_fix.runner.checkout_target_branch")
@patch("integrations.github.tools.ci_fix.runner.ensure_push_ready")
@patch(
    "integrations.github.tools.ci_fix.runner.repair_workspace",
    side_effect=lambda *_a, **kw: nullcontext(kw.get("workspace") or "/workspace"),
)
@patch("integrations.github.tools.ci_fix.runner.gather_ci_fix_context", return_value=_CTX)
@patch("integrations.github.tools.ci_fix.runner.base_has_new_commits", side_effect=[False, True])
def test_run_ci_fix_keeps_the_pushed_fix_visible_when_conflict_recovery_is_blocked(
    _behind: MagicMock,
    _gather: MagicMock,
    _workspace: MagicMock,
    _push_ready: MagicMock,
    _checkout: MagicMock,
    _pre: MagicMock,
    mock_merge: MagicMock,
    _run_fix: MagicMock,
    mock_wait: MagicMock,
    mock_push: MagicMock,
) -> None:
    # Arrange
    from integrations.github.tools.ci_fix.errors import ERR_MERGE_CONFLICT

    mock_merge.side_effect = GitHubCiFixError(
        ERR_MERGE_CONFLICT,
        "Merging main into feat/fix-ci is blocked on 1 file(s) a person must decide: "
        "package.json (changed on both feat/fix-ci and main). "
        "The merge was aborted and no push was made.",
        branch_name="feat/fix-ci",
    )

    # Act
    result = runner.run_ci_fix(
        owner="Tracer-Cloud", repo="opensre", pr_number=4597, github_token="tok"
    )

    # Assert
    mock_push.assert_called_once()
    mock_wait.assert_called_once()
    assert result["success"] is False
    assert result["error_kind"] == ERR_MERGE_CONFLICT
    assert result["checks_state"] == "conflicted"
    assert result["fix_head_sha"] == "new-sha"
    assert result["changed_files"] == ["app.py"]
    assert result["response_text"] == (
        "Pushed a CI fix to feat/fix-ci, but it conflicts with main and the merge could not "
        "be completed: Merging main into feat/fix-ci is blocked on 1 file(s) a person must "
        "decide: package.json (changed on both feat/fix-ci and main). The merge was aborted. "
        "The fix commit stays pushed."
    )


def test_with_push_output_reports_pushed_head_github_will_not_check() -> None:
    # Arrange
    from integrations.github.tools.ci_fix.errors import ERR_MERGE_CONFLICT

    output = runner._base_output(_CTX)
    push = PushResult(branch_name="feat/fix-ci", head_sha="new-sha", changed_files=["app.py"])

    # Act
    result = runner.with_push_output(
        output, push, CheckVerification(state=CheckState.CONFLICTED, check_names=())
    )

    # Assert
    assert result["success"] is False
    assert result["error_kind"] == ERR_MERGE_CONFLICT
    assert result["checks_state"] == "conflicted"
    assert result["response_text"] == (
        "Pushed a CI fix to feat/fix-ci, but GitHub will not start PR checks because the "
        "branch still conflicts with main."
    )


def test_demo_guard_blocks_already_committed_test_edits(tmp_path, monkeypatch) -> None:
    import subprocess

    from integrations.git import head_sha

    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-b", "feat/fix-ci")
    git("config", "user.name", "Demo test")
    git("config", "user.email", "demo@example.com")
    (tmp_path / "test_calculator.py").write_text("assert False\n")
    (tmp_path / "calculator.py").write_text("def add(a,b): return a-b\n")
    git("add", ".")
    git("commit", "-m", "fixture")
    ctx = replace(_CTX, head_sha=head_sha(str(tmp_path)))
    monkeypatch.setattr(runner, "gather_ci_fix_context", lambda **_kw: ctx)
    monkeypatch.setattr(runner, "repair_workspace", lambda *_a, **_kw: nullcontext(str(tmp_path)))
    monkeypatch.setattr(runner, "checkout_target_branch", lambda *_a, **_kw: None)
    monkeypatch.setattr(runner, "ensure_push_ready", lambda **_kw: None)

    def cheating_fix(*_args: Any) -> CodingResult:
        (tmp_path / "test_calculator.py").write_text("assert True\n")
        git("add", ".")
        git("commit", "-m", "weaken test")
        return CodingResult(success=True, summary="green")

    monkeypatch.setattr(runner, "run_fix", cheating_fix)

    def unexpected_push(**_kwargs: Any) -> None:
        raise AssertionError("Unauthorized test edit reached the push stage")

    monkeypatch.setattr(runner, "push_ci_fix", unexpected_push)
    output = runner.run_ci_fix(
        workspace=str(tmp_path), github_token="tok", allowed_paths=frozenset({"calculator.py"})
    )
    assert not output["success"] and output["error_kind"] == ERR_INVALID_INPUT
    assert "outside its authorized scope" in output["response_text"]


def test_demo_guard_sees_test_edits_hidden_inside_the_base_merge_commit(
    tmp_path, monkeypatch
) -> None:
    """A resolver that weakens a test while merging the base must not slip past the scope."""
    import subprocess

    from integrations.git import head_sha
    from integrations.github.tools.ci_fix.base_merge import BaseMergeResult

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=tmp_path, check=True, capture_output=True, text=True
        ).stdout.strip()

    git("init", "-b", "main")
    git("config", "user.name", "Demo test")
    git("config", "user.email", "demo@example.com")
    (tmp_path / "test_calculator.py").write_text("assert add(1, 1) == 2\n")
    (tmp_path / "calculator.py").write_text("def add(a,b): return a-b\n")
    (tmp_path / "README.md").write_text("demo\n")
    git("add", ".")
    git("commit", "-m", "fixture")
    git("checkout", "-b", "feat/fix-ci")
    (tmp_path / "calculator.py").write_text("def add(a,b): return a-b  # head\n")
    git("commit", "-am", "head change")
    source_head = head_sha(str(tmp_path))
    git("checkout", "main")
    (tmp_path / "calculator.py").write_text("def add(a,b): return a-b  # base\n")
    (tmp_path / "README.md").write_text("demo (base)\n")
    git("commit", "-am", "base change")
    git("checkout", "feat/fix-ci")
    # The merge conflicts in calculator.py; the resolver also weakens the test.
    subprocess.run(["git", "merge", "main"], cwd=tmp_path, check=False, capture_output=True)
    (tmp_path / "calculator.py").write_text("def add(a,b): return a+b\n")
    (tmp_path / "test_calculator.py").write_text("assert True\n")
    git("add", "calculator.py", "test_calculator.py")
    git("commit", "--no-edit")
    merge = BaseMergeResult("main", head_sha(str(tmp_path)), resolved_files=("calculator.py",))

    ctx = replace(_CTX, head_sha=source_head)
    monkeypatch.setattr(runner, "gather_ci_fix_context", lambda **_kw: ctx)
    monkeypatch.setattr(runner, "repair_workspace", lambda *_a, **_kw: nullcontext(str(tmp_path)))
    monkeypatch.setattr(runner, "checkout_target_branch", lambda *_a, **_kw: None)
    monkeypatch.setattr(runner, "ensure_push_ready", lambda **_kw: None)
    monkeypatch.setattr(runner, "_merge_base_if_behind", lambda *_a, **_kw: merge)
    monkeypatch.setattr(
        runner, "run_fix", lambda *_a: CodingResult(success=True, summary="merge fixed it")
    )

    def unexpected_push(**_kwargs: Any) -> None:
        raise AssertionError("A merge commit with an unauthorized test edit reached the push")

    monkeypatch.setattr(runner, "push_ci_fix", unexpected_push)
    output = runner.run_ci_fix(
        workspace=str(tmp_path), github_token="tok", allowed_paths=frozenset({"calculator.py"})
    )
    assert not output["success"] and output["error_kind"] == ERR_INVALID_INPUT
    assert "outside its authorized scope" in output["response_text"]
