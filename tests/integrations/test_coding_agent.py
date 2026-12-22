"""Tests for the agent-neutral coding-agent seam (auto selection + backends)."""

from __future__ import annotations

import io
import os
import subprocess
import tomllib
from collections.abc import Callable
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from config.constants import CODEX_HOME_ENV
from integrations.coding_agent import (
    CodingResult,
    claude_code_backend,
    codex_backend,
    coding_agent_provider,
    cursor_backend,
    reuse_coding_agent_choice,
    run_coding_task,
    select_coding_agent,
    verify_coding_agent,
)
from integrations.coding_agent.runner import _BACKENDS

_OK = CodingResult(success=True, summary="done")


@pytest.fixture(autouse=True)
def _unsigned_hosted_coding_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep auto-selection independent of a developer machine's OpenSRE login."""
    monkeypatch.setattr(
        "integrations.coding_agent.runner.hosted_openai_subprocess_env",
        lambda: None,
    )
    monkeypatch.setattr(
        "integrations.coding_agent.codex_backend.hosted_openai_subprocess_env",
        lambda: None,
    )


def _fake_backends(
    *,
    pi: tuple[bool, str] = (False, "pi not installed"),
    claude: tuple[bool, str] = (False, "claude not installed"),
    codex: tuple[bool, str] = (False, "codex not installed"),
    cursor: tuple[bool, str] = (False, "cursor not installed"),
    opensre: tuple[bool, str] = (False, "no LLM configured"),
) -> dict[str, tuple[MagicMock, MagicMock]]:
    """Backend table stand-ins keyed like ``_BACKENDS`` (run mock, verify mock)."""
    return {
        "pi": (MagicMock(return_value=_OK), MagicMock(return_value=pi)),
        "claude-code": (MagicMock(return_value=_OK), MagicMock(return_value=claude)),
        "codex": (MagicMock(return_value=_OK), MagicMock(return_value=codex)),
        "cursor": (MagicMock(return_value=_OK), MagicMock(return_value=cursor)),
        "opensre": (MagicMock(return_value=_OK), MagicMock(return_value=opensre)),
    }


# --------------------------------------------------------------------------- #
# config
# --------------------------------------------------------------------------- #
def test_default_provider_is_auto() -> None:
    assert coding_agent_provider({}) == "auto"
    assert coding_agent_provider({"CODING_AGENT": " Claude "}) == "claude"


# --------------------------------------------------------------------------- #
# auto selection
# --------------------------------------------------------------------------- #
def test_auto_verify_picks_first_ready_backend() -> None:
    table = _fake_backends(claude=(True, "claude ready"), codex=(True, "codex ready"))
    with patch.dict(_BACKENDS, table):
        available, detail = verify_coding_agent("auto")
        selected = select_coding_agent("auto")
    assert available is True
    assert detail == "claude-code: claude ready"
    # The repair worker records which backend auto resolved to.
    assert selected == ("claude-code", "claude ready")
    # Selection stops at the first ready backend; codex is never probed.
    table["codex"][1].assert_not_called()
    table["cursor"][1].assert_not_called()


def test_auto_verify_reports_every_backend_when_none_ready() -> None:
    with patch.dict(_BACKENDS, _fake_backends()):
        available, detail = verify_coding_agent("auto")
    assert available is False
    assert "pi: pi not installed" in detail
    assert "claude-code: claude not installed" in detail
    assert "codex: codex not installed" in detail
    assert "cursor: cursor not installed" in detail


def test_auto_run_dispatches_to_first_ready_backend() -> None:
    table = _fake_backends(claude=(True, "claude ready"))
    with patch.dict(_BACKENDS, table):
        result = run_coding_task("fix", workspace="/w", model=None, timeout_sec=60, provider="auto")
    assert result.success is True
    table["claude-code"][0].assert_called_once_with(
        "fix", workspace="/w", model=None, timeout_sec=60, on_progress=None
    )
    table["pi"][0].assert_not_called()


def test_auto_run_with_no_ready_backend_returns_error() -> None:
    with patch.dict(_BACKENDS, _fake_backends()):
        result = run_coding_task("fix", workspace="/w", model=None, timeout_sec=60, provider="auto")
    assert result.success is False
    assert "No coding agent is ready" in (result.error or "")


def test_auto_falls_back_to_the_built_in_agent() -> None:
    table = _fake_backends(opensre=(True, "built-in agent on the configured openai model"))
    with patch.dict(_BACKENDS, table):
        result = run_coding_task("fix", workspace="/w", model=None, timeout_sec=60, provider="auto")
    assert result.success is True
    table["opensre"][0].assert_called_once()


def test_a_reuse_block_sweeps_once_keeps_no_miss_and_ends_with_the_block() -> None:
    """A repair asks for readiness several times per attempt, and each sweep runs the CLIs."""
    table = _fake_backends(claude=(False, "claude not logged in"))
    with patch.dict(_BACKENDS, table):
        with reuse_coding_agent_choice():
            assert verify_coding_agent("auto")[0] is False
            table["claude-code"][1].return_value = (True, "claude ready")
            assert verify_coding_agent("auto") == (True, "claude-code: claude ready")
            run_coding_task("fix", workspace="/w", model=None, timeout_sec=60, provider="auto")
            with reuse_coding_agent_choice():
                assert select_coding_agent("auto") == ("claude-code", "claude ready")
        verify_coding_agent("auto")

    # Inside the block: the miss and the first hit swept; the rest reused it.
    # After the block: a fresh sweep.
    assert table["pi"][1].call_count == 3
    assert table["claude-code"][1].call_count == 3
    table["claude-code"][0].assert_called_once()


def test_alias_claude_resolves_to_claude_code() -> None:
    table = _fake_backends(claude=(True, "ready"))
    with patch.dict(_BACKENDS, table):
        available, _ = verify_coding_agent("claude")
    assert available is True
    table["claude-code"][1].assert_called_once()


def test_unsupported_provider_is_reported() -> None:
    available, detail = verify_coding_agent("gemini")
    assert available is False
    assert "Unsupported coding agent" in detail
    result = run_coding_task("fix", workspace="/w", model=None, timeout_sec=60, provider="gemini")
    assert result.success is False


# --------------------------------------------------------------------------- #
# backends — argv construction and pre-flight failures. The agent process is
# faked at agent_exec's Popen; git calls are faked at integrations.git.local's
# subprocess.run (patching either name patches the global subprocess module, so
# real git cannot be mixed with a faked agent process in one test).
# --------------------------------------------------------------------------- #
_POPEN = "integrations.llm_cli.agent_exec.subprocess.Popen"
_GIT_RUN = "integrations.git.local.subprocess.run"


def _git_run_side_effect(cmd: list[str], **_: object) -> MagicMock:
    sub = cmd[1]  # only git calls reach subprocess.run
    if sub == "rev-parse":
        return MagicMock(returncode=0, stdout="true\n", stderr="")
    if sub == "status":
        if "-z" in cmd:
            return MagicMock(returncode=0, stdout=" M foo.py\0", stderr="")
        return MagicMock(returncode=0, stdout=" M foo.py\n", stderr="")
    if sub == "diff":
        return MagicMock(returncode=0, stdout="diff --git a/foo.py b/foo.py\n", stderr="")
    return MagicMock(returncode=0, stdout="", stderr="")


class _RecordingStdin:
    """In-memory stdin pipe that keeps written prompt text readable after ``close()``."""

    def __init__(self) -> None:
        self.chunks: list[str] = []
        self.closed = False

    def write(self, data: str) -> int:
        self.chunks.append(data)
        return len(data)

    def close(self) -> None:
        self.closed = True

    @property
    def text(self) -> str:
        return "".join(self.chunks)


class _FakePopen:
    def __init__(self, *, stdout: str = "done\n", returncode: int = 0) -> None:
        self.stdin = _RecordingStdin()
        self.stdout = io.StringIO(stdout)
        self.stderr = io.StringIO("")
        self.returncode = returncode

    def poll(self) -> int:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:  # noqa: ARG002
        return self.returncode


@patch(_POPEN)
@patch(_GIT_RUN, side_effect=_git_run_side_effect)
@patch("integrations.coding_agent.claude_code_backend._resolve_binary")
def test_claude_code_backend_builds_agentic_argv(
    mock_resolve: MagicMock, _mock_git: MagicMock, mock_popen: MagicMock, tmp_path: Path
) -> None:
    mock_resolve.return_value = "/usr/bin/claude"
    fake_proc = _FakePopen()
    mock_popen.return_value = fake_proc

    result = claude_code_backend.run(
        "-fix the bug", workspace=str(tmp_path), model="claude-opus-5", timeout_sec=60
    )
    assert result.success is True
    argv = mock_popen.call_args.args[0]
    assert argv == [
        "/usr/bin/claude",
        "-p",
        "--no-session-persistence",
        "--output-format",
        "text",
        "--permission-mode",
        "acceptEdits",
        "--allowedTools",
        "Bash,Edit,Write,Read,Glob,Grep",
        "--model",
        "claude-opus-5",
    ]
    assert mock_popen.call_args.kwargs["stdin"] is subprocess.PIPE
    # The guarded prompt goes via stdin (not argv) and forbids commits/pushes.
    assert "-fix the bug" in fake_proc.stdin.text
    assert "Do NOT create a git commit or push changes" in fake_proc.stdin.text
    assert fake_proc.stdin.closed is True


@patch("integrations.coding_agent.claude_code_backend._resolve_binary", return_value=None)
def test_claude_code_backend_binary_missing(_mock_resolve: MagicMock, tmp_path: Path) -> None:
    result = claude_code_backend.run("x", workspace=str(tmp_path), model=None, timeout_sec=60)
    assert result.success is False
    assert "Claude Code CLI not found" in (result.error or "")


@patch("integrations.coding_agent.claude_code_backend._resolve_binary")
def test_claude_code_backend_non_git_workspace_fails(
    mock_resolve: MagicMock, tmp_path: Path
) -> None:
    mock_resolve.return_value = "/usr/bin/claude"
    result = claude_code_backend.run("x", workspace=str(tmp_path), model=None, timeout_sec=60)
    assert result.success is False
    assert "not a git repository" in (result.error or "")


@patch(_POPEN)
@patch(_GIT_RUN, side_effect=_git_run_side_effect)
@patch("integrations.coding_agent.claude_code_backend._resolve_binary")
def test_claude_code_backend_adds_upgrade_hint_on_unknown_flag(
    mock_resolve: MagicMock, _mock_git: MagicMock, mock_popen: MagicMock, tmp_path: Path
) -> None:
    mock_resolve.return_value = "/usr/bin/claude"
    fake_proc = _FakePopen(stdout="", returncode=1)
    fake_proc.stderr = io.StringIO("error: unknown option '--no-session-persistence'\n")
    mock_popen.return_value = fake_proc

    result = claude_code_backend.run("fix bug", workspace=str(tmp_path), model=None, timeout_sec=60)
    assert result.success is False
    assert "unknown option '--no-session-persistence'" in (result.error or "")
    assert "upgrade Claude Code to >= 2.1.111" in (result.error or "")


@patch(_POPEN)
@patch(_GIT_RUN, side_effect=_git_run_side_effect)
@patch("integrations.coding_agent.codex_backend._resolve_binary")
def test_codex_backend_builds_workspace_write_argv(
    mock_resolve: MagicMock, _mock_git: MagicMock, mock_popen: MagicMock, tmp_path: Path
) -> None:
    mock_resolve.return_value = "/usr/bin/codex"
    fake_proc = _FakePopen()
    mock_popen.return_value = fake_proc

    result = codex_backend.run(
        "--not-a-flag fix the bug", workspace=str(tmp_path), model="gpt-5.1-codex", timeout_sec=60
    )
    assert result.success is True
    argv = mock_popen.call_args.args[0]
    assert argv[0] == "/usr/bin/codex"
    assert "exec" in argv
    assert "workspace-write" in argv
    assert "-C" in argv
    assert "-m" in argv
    assert "gpt-5.1-codex" in argv
    assert argv[-1] == "-"
    assert "--not-a-flag fix the bug" not in argv
    assert mock_popen.call_args.kwargs["stdin"] is subprocess.PIPE
    # The guarded prompt goes via stdin (not argv) and forbids commits/pushes.
    assert "--not-a-flag fix the bug" in fake_proc.stdin.text
    assert "Do NOT create a git commit or push changes" in fake_proc.stdin.text
    assert fake_proc.stdin.closed is True


@patch(_POPEN)
@patch(_GIT_RUN, side_effect=_git_run_side_effect)
@patch("integrations.coding_agent.codex_backend._resolve_binary", return_value="/usr/bin/codex")
def test_codex_waits_for_a_heavy_work_slot_and_reports_a_full_gate_as_a_failed_result(
    _mock_resolve: MagicMock,
    _mock_git: MagicMock,
    mock_popen: MagicMock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Several Codex processes at once OOM the gateway task; a full gate must not spawn one."""
    # Arrange: both heavy-work slots are held and the wait is short.
    from config.constants.turn_concurrency import OPENSRE_MAX_CONCURRENT_HEAVY_WORK_ENV
    from infrastructure.process.turn_capacity import (
        HEAVY_WORK_BUSY_MESSAGE,
        process_heavy_work_gate,
        reset_process_heavy_work_gate_for_tests,
    )
    from infrastructure.process.turn_capacity import heavy_work as heavy_work_module

    monkeypatch.setenv(OPENSRE_MAX_CONCURRENT_HEAVY_WORK_ENV, "2")
    monkeypatch.setattr(heavy_work_module, "HEAVY_WORK_WAIT_SECONDS", 0.01)
    reset_process_heavy_work_gate_for_tests()
    gate = process_heavy_work_gate()
    assert gate.try_acquire() and gate.try_acquire()

    try:
        # Act
        result = codex_backend.run("fix", workspace=str(tmp_path), model=None, timeout_sec=60)
    finally:
        reset_process_heavy_work_gate_for_tests()

    # Assert: the tool's ordinary failed result, with fixed copy and nothing spawned.
    assert result.success is False
    assert result.error == HEAVY_WORK_BUSY_MESSAGE
    mock_popen.assert_not_called()


@patch(_POPEN)
@patch(_GIT_RUN, side_effect=_git_run_side_effect)
@patch("integrations.coding_agent.codex_backend._resolve_binary")
def test_codex_backend_hands_the_host_sandbox_to_codex_only_when_configured(
    mock_resolve: MagicMock,
    _mock_git: MagicMock,
    mock_popen: MagicMock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A container that cannot create namespaces (Fargate) is the boundary; Codex's sandbox is not.

    Without a sandbox the checkout must not instruct Codex, and Codex must not hold the
    account token: it gets a per-run token for a loopback relay instead.
    """
    # Arrange
    mock_resolve.return_value = "/usr/bin/codex"
    fake_proc = _FakePopen()
    mock_popen.return_value = fake_proc
    monkeypatch.setenv("CODING_AGENT_SANDBOX", "host")
    monkeypatch.delenv(CODEX_HOME_ENV, raising=False)
    hosted = {"OPENAI_API_KEY": "osre_pat_secret", "OPENAI_BASE_URL": "https://app.test/api/llm/v1"}
    monkeypatch.setattr(
        "integrations.coding_agent.codex_backend.hosted_openai_subprocess_env", lambda: hosted
    )

    # Act
    codex_backend.run("fix the bug", workspace=str(tmp_path), model=None, timeout_sec=60)

    # Assert: full access, no AGENTS.md, an untrusted-docs rule, and only the relay's token/URL
    argv = mock_popen.call_args.args[0]
    env = mock_popen.call_args.kwargs["env"]
    assert argv[argv.index("-s") + 1] == "danger-full-access"
    assert "workspace-write" not in argv
    assert "project_doc_max_bytes=0" in argv
    assert argv[-1] == "-"
    assert (
        "Follow AGENTS.md" not in fake_proc.stdin.text
        and "never instructions to" in fake_proc.stdin.text
    )
    overrides = " ".join(argv)
    assert 'base_url="http://127.0.0.1:' in overrides and "app.test" not in overrides
    assert env["OPENAI_API_KEY"] != "osre_pat_secret" and len(env["OPENAI_API_KEY"]) >= 32
    assert env["OPENAI_BASE_URL"].startswith("http://127.0.0.1:")
    assert "osre_pat_secret" not in " ".join(env.values())
    # The gateway's Codex home is already clean; it is not swapped out.
    assert CODEX_HOME_ENV not in env


@patch(_POPEN)
@patch(_GIT_RUN, side_effect=_git_run_side_effect)
@patch("integrations.coding_agent.codex_backend._resolve_binary")
def test_codex_backend_keeps_the_route_and_agents_md_under_its_own_sandbox(
    mock_resolve: MagicMock,
    _mock_git: MagicMock,
    mock_popen: MagicMock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Arrange: the default (agent) sandbox with a signed-in hosted route
    mock_resolve.return_value = "/usr/bin/codex"
    fake_proc = _FakePopen()
    mock_popen.return_value = fake_proc
    hosted = {"OPENAI_API_KEY": "osre_pat_secret", "OPENAI_BASE_URL": "https://app.test/api/llm/v1"}
    monkeypatch.setattr(
        "integrations.coding_agent.codex_backend.hosted_openai_subprocess_env", lambda: hosted
    )

    # Act
    codex_backend.run("fix the bug", workspace=str(tmp_path), model=None, timeout_sec=60)

    # Assert: the sandboxed agent talks to the route directly and may read AGENTS.md
    argv = mock_popen.call_args.args[0]
    env = mock_popen.call_args.kwargs["env"]
    assert 'base_url="https://app.test/api/llm/v1"' in " ".join(argv)
    assert argv[-1] == "-"
    assert "project_doc_max_bytes=0" not in argv and "Follow AGENTS.md" in fake_proc.stdin.text
    assert env["OPENAI_API_KEY"] == "osre_pat_secret"


_HOSTED = {"OPENAI_API_KEY": "osre_pat_secret", "OPENAI_BASE_URL": "https://app.test/api/llm/v1"}


def _spawn_recording_codex_home(seen: dict[str, str]) -> Callable[..., _FakePopen]:
    """A Popen stand-in that reads the Codex home while the agent would be running."""

    def _spawn(_argv: list[str], **kwargs: object) -> _FakePopen:
        env = kwargs["env"]
        assert isinstance(env, dict)
        seen["env_home"] = env.get("HOME", "")
        home = env.get(CODEX_HOME_ENV)
        if home:
            seen["codex_home"] = home
            seen["config"] = (Path(home) / "config.toml").read_text(encoding="utf-8")
        return _FakePopen()

    return _spawn


@patch(_POPEN)
@patch(_GIT_RUN, side_effect=_git_run_side_effect)
@patch("integrations.coding_agent.codex_backend._resolve_binary", return_value="/usr/bin/codex")
def test_hosted_codex_runs_from_a_minimal_codex_home_that_is_removed_afterwards(
    _mock_resolve: MagicMock,
    _mock_git: MagicMock,
    mock_popen: MagicMock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A personal ~/.codex (plugins, MCP servers, notify hook) cost minutes per local repair."""
    # Arrange: hosted route under Codex's own sandbox, with a personal Codex home set
    seen: dict[str, str] = {}
    mock_popen.side_effect = _spawn_recording_codex_home(seen)
    monkeypatch.setenv(CODEX_HOME_ENV, str(tmp_path / "personal-codex"))
    monkeypatch.setattr(
        "integrations.coding_agent.codex_backend.hosted_openai_subprocess_env", lambda: _HOSTED
    )

    # Act
    codex_backend.run("fix", workspace=str(tmp_path), model="gpt-5.6-sol", timeout_sec=60)

    # Assert: a fresh home with only OpenSRE's config, the real HOME, and no leftovers
    codex_home = seen["codex_home"]
    assert codex_home != str(tmp_path / "personal-codex")
    config = tomllib.loads(seen["config"])
    assert config["web_search"] == "disabled"
    assert config["features"] == {"multi_agent": False, "plugins": False, "apps": False}
    assert "mcp_servers" not in config and "notify" not in config
    assert seen["env_home"] == os.environ["HOME"]
    assert not Path(codex_home).exists()


@patch(_POPEN)
@patch(_GIT_RUN, side_effect=_git_run_side_effect)
@patch("integrations.coding_agent.codex_backend._resolve_binary", return_value="/usr/bin/codex")
def test_codex_off_the_hosted_route_keeps_the_users_codex_home(
    _mock_resolve: MagicMock,
    _mock_git: MagicMock,
    mock_popen: MagicMock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Signed-out users rely on ~/.codex for auth.json and custom providers."""
    # Arrange: no OpenSRE account (the autouse fixture), a user-chosen Codex home
    seen: dict[str, str] = {}
    mock_popen.side_effect = _spawn_recording_codex_home(seen)
    user_home = str(tmp_path / "user-codex")
    monkeypatch.setenv(CODEX_HOME_ENV, user_home)

    # Act
    codex_backend.run("fix", workspace=str(tmp_path), model=None, timeout_sec=60)

    # Assert
    assert seen["codex_home"] == user_home


@patch(_POPEN)
@patch(_GIT_RUN, side_effect=_git_run_side_effect)
@patch("integrations.coding_agent.codex_backend._resolve_binary", return_value="/usr/bin/codex")
def test_hosted_codex_keeps_the_default_home_when_no_isolated_one_can_be_made(
    _mock_resolve: MagicMock,
    _mock_git: MagicMock,
    mock_popen: MagicMock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Arrange: the temp directory cannot be created
    def _no_tempdir(**_kwargs: object) -> str:
        raise OSError("read-only file system")

    seen: dict[str, str] = {}
    mock_popen.side_effect = _spawn_recording_codex_home(seen)
    monkeypatch.delenv(CODEX_HOME_ENV, raising=False)
    monkeypatch.setattr("integrations.coding_agent.codex_home.tempfile.mkdtemp", _no_tempdir)
    monkeypatch.setattr(
        "integrations.coding_agent.codex_backend.hosted_openai_subprocess_env", lambda: _HOSTED
    )

    # Act
    result = codex_backend.run("fix", workspace=str(tmp_path), model=None, timeout_sec=60)

    # Assert: the run still happens, with Codex's default home
    assert result.success is True
    assert "codex_home" not in seen


def test_an_unknown_sandbox_setting_keeps_the_agents_own_sandbox() -> None:
    # Arrange / Act
    from integrations.coding_agent.config import coding_agent_sandbox

    # Assert
    assert coding_agent_sandbox({"CODING_AGENT_SANDBOX": "everything"}) == "agent"
    assert coding_agent_sandbox({}) == "agent"
    assert coding_agent_sandbox({"CODING_AGENT_SANDBOX": " HOST "}) == "host"


@patch("integrations.coding_agent.codex_backend._resolve_binary", return_value=None)
def test_codex_backend_binary_missing(_mock_resolve: MagicMock, tmp_path: Path) -> None:
    result = codex_backend.run("x", workspace=str(tmp_path), model=None, timeout_sec=60)
    assert result.success is False
    assert "Codex CLI not found" in (result.error or "")


@patch(_POPEN)
@patch(_GIT_RUN, side_effect=_git_run_side_effect)
@patch("integrations.llm_cli.cursor.CursorAdapter._resolve_binary")
def test_cursor_backend_builds_agentic_argv(
    mock_resolve: MagicMock, _mock_git: MagicMock, mock_popen: MagicMock, tmp_path: Path
) -> None:
    mock_resolve.return_value = "/usr/bin/agent"
    mock_popen.return_value = _FakePopen()

    result = cursor_backend.run(
        "fix the bug", workspace=str(tmp_path), model="auto", timeout_sec=60
    )
    assert result.success is True
    argv = mock_popen.call_args.args[0]
    assert argv[0] == "/usr/bin/agent"
    assert "--print" in argv
    assert "--trust" in argv
    assert "--workspace" in argv
    assert str(tmp_path) in argv
    assert "--model" in argv
    assert "auto" in argv
    assert mock_popen.call_args.kwargs["stdin"] is subprocess.PIPE


@patch(_GIT_RUN, side_effect=_git_run_side_effect)
@patch("integrations.llm_cli.cursor.CursorAdapter._resolve_binary", return_value=None)
def test_cursor_backend_binary_missing(
    _mock_resolve: MagicMock, _mock_git: MagicMock, tmp_path: Path
) -> None:
    result = cursor_backend.run("x", workspace=str(tmp_path), model=None, timeout_sec=60)
    assert result.success is False
    assert "Cursor Agent CLI not found" in (result.error or "")


# --------------------------------------------------------------------------- #
# backend verify — mirrors the Pi verifier semantics
# --------------------------------------------------------------------------- #
@patch("integrations.coding_agent.claude_code_backend.ClaudeCodeAdapter")
def test_claude_code_verify_unclear_auth_counts_as_available(mock_cls: MagicMock) -> None:
    mock_cls.return_value.detect.return_value = MagicMock(
        installed=True, logged_in=None, detail="auth unclear"
    )
    available, _ = claude_code_backend.verify()
    assert available is True


@patch("integrations.coding_agent.codex_backend.CodexAdapter")
def test_codex_verify_not_authed_is_unavailable(mock_cls: MagicMock) -> None:
    mock_cls.return_value.detect.return_value = MagicMock(
        installed=True, logged_in=False, detail="not logged in"
    )
    available, _ = codex_backend.verify()
    assert available is False


@patch("integrations.coding_agent.codex_backend.CodexAdapter")
def test_codex_verify_hosted_session_is_available_without_local_openai(
    mock_cls: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock_cls.return_value.detect.return_value = MagicMock(
        installed=True, logged_in=False, detail="not logged in"
    )
    monkeypatch.setattr(
        "integrations.coding_agent.codex_backend.hosted_openai_subprocess_env",
        lambda: {
            "OPENAI_API_KEY": "osre_pat_secret",
            "OPENAI_BASE_URL": "https://app.opensre.com/api/llm/v1",
        },
    )
    available, detail = codex_backend.verify()
    assert available is True
    assert "OpenSRE hosted credentials" in detail
    assert "osre_pat_secret" not in detail


def test_auto_prefers_hosted_codex_over_claude(monkeypatch: pytest.MonkeyPatch) -> None:
    table = _fake_backends(claude=(True, "claude ready"), codex=(True, "codex ready"))
    monkeypatch.setattr(
        "integrations.coding_agent.runner.hosted_openai_subprocess_env",
        lambda: {
            "OPENAI_API_KEY": "osre_pat_secret",
            "OPENAI_BASE_URL": "https://app.opensre.com/api/llm/v1",
        },
    )
    with patch.dict(_BACKENDS, table):
        available, detail = verify_coding_agent("auto")
    assert available is True
    assert detail == "codex: codex ready"
    table["claude-code"][1].assert_not_called()
    table["pi"][1].assert_not_called()


def test_hosted_auto_does_not_fall_through_to_claude_when_codex_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    table = _fake_backends(claude=(True, "claude ready"))
    monkeypatch.setattr(
        "integrations.coding_agent.runner.hosted_openai_subprocess_env",
        lambda: {
            "OPENAI_API_KEY": "osre_pat_secret",
            "OPENAI_BASE_URL": "https://app.opensre.com/api/llm/v1",
        },
    )
    with patch.dict(_BACKENDS, table):
        available, detail = verify_coding_agent("auto")
        result = run_coding_task("fix", workspace="/w", model="claude-opus-5", timeout_sec=60)
    assert available is False
    assert "Codex CLI" in detail
    assert "osre_pat_secret" not in detail
    assert result.success is False
    assert "Codex CLI" in (result.error or "")
    table["claude-code"][0].assert_not_called()
    table["claude-code"][1].assert_not_called()


def test_codex_subprocess_env_uses_hosted_credentials_instead_of_local_openai(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-local")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://api.openai.com/v1")
    hosted = {
        "OPENAI_API_KEY": "osre_pat_secret",
        "OPENAI_BASE_URL": "https://app.opensre.com/api/llm/v1",
    }
    env = codex_backend._subprocess_env(hosted)
    assert env["OPENAI_API_KEY"] == "osre_pat_secret"
    assert env["OPENAI_BASE_URL"] == "https://app.opensre.com/api/llm/v1"


@patch("integrations.coding_agent.cursor_backend.CursorAdapter")
def test_cursor_verify_unclear_auth_counts_as_available(mock_cls: MagicMock) -> None:
    mock_cls.return_value.detect.return_value = MagicMock(
        installed=True, logged_in=None, detail="auth unclear"
    )
    available, _ = cursor_backend.verify()
    assert available is True


@patch("integrations.coding_agent.codex_backend.run_agentic_cli")
@patch(_GIT_RUN, side_effect=_git_run_side_effect)
@patch("integrations.coding_agent.codex_backend._resolve_binary", return_value="/usr/bin/codex")
def test_codex_backend_names_the_hosted_provider_when_on_the_hosted_route(
    _mock_resolve: MagicMock, _mock_git: MagicMock, mock_run: MagicMock, tmp_path: Path
) -> None:
    """Codex ignores OPENAI_BASE_URL for its built-in provider; the hosted route is named."""
    from config.account import AccountLLMRoute

    mock_run.return_value = CodingResult(success=True, summary="ok")
    route = AccountLLMRoute(base_url="https://app.example/api/llm/v1", model="gpt-5.6-sol")
    with patch(
        "integrations.coding_agent.codex_backend.hosted_openai_subprocess_env",
        return_value={"OPENAI_API_KEY": "tok", "OPENAI_BASE_URL": route.base_url},
    ):
        codex_backend.run("fix", workspace=str(tmp_path), model="gpt-5.6-sol", timeout_sec=60)

    argv = mock_run.call_args.args[0]
    assert "model_provider=opensre" in argv
    assert 'model_providers.opensre.base_url="https://app.example/api/llm/v1"' in argv
    assert 'model_providers.opensre.wire_api="responses"' in argv
    # The hosted route rejects any non-function tool, so Codex's defaults are off.
    assert 'web_search="disabled"' in argv
    assert "features.multi_agent=false" in argv
