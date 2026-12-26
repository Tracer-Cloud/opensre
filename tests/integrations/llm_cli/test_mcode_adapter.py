"""Tests for the MiniMax Code CLI adapter (detect / build / parse / failure / registry)."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from integrations.llm_cli.mcode import MiniMaxCodeAdapter
from integrations.llm_cli.registry import get_cli_provider_registration

# Captured from `mcode exec` (MiniMax Code 0.8.4) in a signed-out data directory.
_SIGNED_OUT = (
    "mcode exec failed: Sign in to MiniMax to use Agent features. Run `mcode login`, then retry.\n"
)


@patch("integrations.llm_cli.binary_resolver.shutil.which", return_value="/usr/bin/mcode")
@patch("integrations.llm_cli.probe_utils.subprocess.run")
def test_detect_installed_leaves_auth_to_the_run(
    mock_run: MagicMock, mock_which: MagicMock
) -> None:
    mock_run.return_value = MagicMock(returncode=0, stdout="0.8.4\n", stderr="")
    probe = MiniMaxCodeAdapter().detect()
    assert probe.installed is True
    assert probe.version == "0.8.4"
    assert probe.logged_in is None


@patch("integrations.llm_cli.mcode._fallback_mcode_paths", return_value=[])
@patch("integrations.llm_cli.binary_resolver.shutil.which", return_value=None)
def test_detect_not_installed(mock_which: MagicMock, mock_fallback: MagicMock) -> None:
    probe = MiniMaxCodeAdapter().detect()
    assert probe.installed is False
    assert "MiniMax Code CLI not found" in probe.detail


@patch("integrations.llm_cli.binary_resolver.shutil.which", return_value="/usr/bin/mcode")
def test_build_reads_prompt_from_stdin(mock_which: MagicMock) -> None:
    inv = MiniMaxCodeAdapter().build(prompt="- reply pong", model=None, workspace="/tmp/project")
    assert inv.argv == ("/usr/bin/mcode", "exec", "--input", "-")
    assert inv.stdin == "- reply pong"
    assert inv.cwd == "/tmp/project"


@patch("integrations.llm_cli.binary_resolver.shutil.which", return_value="/usr/bin/mcode")
def test_build_adds_model_flag(mock_which: MagicMock) -> None:
    inv = MiniMaxCodeAdapter().build(
        prompt="hi", model="minimax/MiniMax-M3", workspace="/tmp/project"
    )
    assert inv.argv[-2:] == ("--model", "minimax/MiniMax-M3")


@patch("integrations.llm_cli.binary_resolver.shutil.which", return_value="/usr/bin/mcode")
def test_build_forwards_minimax_code_env_only(
    mock_which: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MINIMAX_DATA_DIR", "/tmp/mcode-data")
    monkeypatch.setenv("MAVIS_REGION", "cn")
    monkeypatch.setenv("OPENAI_API_KEY", "other-vendor")
    env = MiniMaxCodeAdapter().build(prompt="hi", model=None, workspace="/tmp/project").env
    assert env is not None
    assert env["MINIMAX_DATA_DIR"] == "/tmp/mcode-data"
    assert env["MAVIS_REGION"] == "cn"
    assert "OPENAI_API_KEY" not in env


def test_parse_returns_stripped_answer() -> None:
    assert MiniMaxCodeAdapter().parse(stdout="pong\n", stderr="", returncode=0) == "pong"


def test_parse_rejects_empty_answer() -> None:
    with pytest.raises(RuntimeError):
        MiniMaxCodeAdapter().parse(stdout="\n", stderr="", returncode=0)


def test_explain_failure_signed_out_hints_login() -> None:
    msg = MiniMaxCodeAdapter().explain_failure(stdout="", stderr=_SIGNED_OUT, returncode=3)
    assert "Not logged in. Run: mcode login" in msg


def test_registry_entry() -> None:
    reg = get_cli_provider_registration("mcode")
    assert reg is not None
    assert reg.model_env_key == "MCODE_MODEL"
    assert isinstance(reg.adapter_factory(), MiniMaxCodeAdapter)
