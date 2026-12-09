"""Tests for the Kimi CLI adapter (Kimi Code and the retired kimi-cli)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from integrations.llm_cli.auth_check import check_cli_auth
from integrations.llm_cli.base import CLIProbe
from integrations.llm_cli.kimi import KimiAdapter, _classify_kimi_cli, _kimi_cli, _KimiCli
from integrations.llm_cli.runner import CLIBackedLLMClient
from tests.integrations.llm_cli.testing_helpers import write_fake_runnable_cli_bin

# Version banners captured from the real CLIs.
_KIMI_CODE_VERSION = "2.9.1\n"
_LEGACY_VERSION = "kimi, version 1.40.0\n"
_RETIRED_VERSION = (
    "kimi, version 1.52.0\n"
    "kimi-cli is no longer maintained. Please use the new Kimi Code CLI. "
    "Install: curl -fsSL https://code.kimi.com/kimi-code/install.sh | bash\n"
)
# What ``kimi login`` writes: the token itself lands in ``credentials/kimi-code.json``.
_LOGIN_TOKEN = '{"access_token": "at", "refresh_token": "rt", "expires_at": 1796765153}'
# What Kimi Code leaves in that file after the server rejects the stored login.
_REJECTED_LOGIN_TOKEN = '{"access_token": "", "refresh_token": "", "expires_at": 0}'
_OAUTH_FILE_PROVIDER = (
    '[providers."managed:kimi-code"]\napi_key = ""\n'
    '[providers."managed:kimi-code".oauth]\nstorage = "file"\nkey = "oauth/kimi-code"\n'
)


# Records captured from ``kimi -p "read the note" --output-format stream-json`` (Kimi Code 2.9.1).
_FINAL_ANSWER = 'Final answer.\n{"ok": true}'
_STREAM_JSON_RECORDS = "".join(
    json.dumps(record) + "\n"
    for record in (
        {"role": "meta", "type": "system.version", "version": "2.9.1"},
        {
            "role": "assistant",
            "content": "Reading the note first.",
            "tool_calls": [
                {
                    "type": "function",
                    "id": "call_1",
                    "function": {"name": "Read", "arguments": '{"path":"note.txt"}'},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": "1\thello from the note"},
        {"role": "assistant", "content": _FINAL_ANSWER},
        {
            "role": "meta",
            "type": "session.resume_hint",
            "session_id": "s1",
            "command": "kimi -r s1",
            "content": "To resume this session: kimi -r s1",
        },
    )
)


@pytest.fixture(autouse=True)
def _no_kimi_code_home_of_this_machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``build()`` and ``detect()`` read Kimi Code's home; keep them off the real one."""
    monkeypatch.setenv("KIMI_CODE_HOME", str(tmp_path / "no-kimi-code-home"))


def _proc(stdout: str, returncode: int = 0) -> MagicMock:
    m = MagicMock()
    m.returncode = returncode
    m.stdout = stdout
    m.stderr = ""
    return m


def _version_proc() -> MagicMock:
    return _proc(_LEGACY_VERSION)


def _write_home(home: Path, files: dict[str, str]) -> None:
    for relative, content in files.items():
        path = home / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def _version_only(version_output: str) -> object:
    """``subprocess.run`` stand-in for a CLI that must only be asked for its version."""

    def side_effect(args: list[str], **_kwargs: object) -> MagicMock:
        if args[1:] == ["--version"]:
            return _proc(version_output)
        raise AssertionError(f"Unexpected call: {args}")

    return side_effect


@pytest.mark.parametrize(
    ("version_output", "expected"),
    [
        ("0.38.0\n", _KimiCli.KIMI_CODE),
        (_KIMI_CODE_VERSION, _KimiCli.KIMI_CODE),
        ("2.10.0-canary.20261208020426-ea66aaf\n", _KimiCli.KIMI_CODE),
        (_LEGACY_VERSION, _KimiCli.LEGACY),
        ("kimi, version 1.51.0\n", _KimiCli.LEGACY),
        (_RETIRED_VERSION, _KimiCli.RETIRED),
    ],
)
def test_classify_kimi_cli_from_version_banner(version_output: str, expected: _KimiCli) -> None:
    assert _classify_kimi_cli(version_output) is expected


@patch("integrations.llm_cli.kimi.subprocess.run")
@patch("integrations.llm_cli.binary_resolver.shutil.which", return_value="/usr/bin/kimi")
def test_detect_kimi_code_reads_stored_login_without_login_status(
    _mock_which: MagicMock, mock_run: MagicMock, tmp_path: Path
) -> None:
    """Kimi Code has no ``login status``; ``kimi login`` leaves a token file instead."""
    mock_run.side_effect = _version_only(_KIMI_CODE_VERSION)
    _write_home(
        tmp_path,
        {"config.toml": _OAUTH_FILE_PROVIDER, "credentials/kimi-code.json": _LOGIN_TOKEN},
    )

    with patch.dict(os.environ, {"KIMI_CODE_HOME": str(tmp_path)}, clear=True):
        probe = KimiAdapter().detect()

    assert probe.installed is True
    assert probe.logged_in is True
    assert probe.version == "2.9.1"
    assert probe.detail == "Authenticated via kimi login."


@pytest.mark.parametrize(
    ("home_files", "env", "expected"),
    [
        ({}, {}, False),
        ({"config.toml": _OAUTH_FILE_PROVIDER}, {}, False),
        (
            {
                "config.toml": _OAUTH_FILE_PROVIDER,
                "credentials/kimi-code.json": _REJECTED_LOGIN_TOKEN,
            },
            {},
            False,
        ),
        # A token left by another login does not sign this provider in.
        (
            {"config.toml": _OAUTH_FILE_PROVIDER, "credentials/other.json": _LOGIN_TOKEN},
            {},
            False,
        ),
        ({"credentials/kimi-code.json": _LOGIN_TOKEN}, {}, False),
        ({"config.toml": '[providers.p]\napi_key = "sk-inline"\n'}, {}, True),
        (
            {"config.toml": '[providers.p]\napi_key_env = "MY_KIMI_KEY"\n'},
            {"MY_KIMI_KEY": "sk-env"},
            True,
        ),
        ({"config.toml": '[providers.p.env]\nKIMI_API_KEY = "sk-table"\n'}, {}, True),
        # Without a config file, Kimi Code takes a model and its key from the environment.
        ({}, {"KIMI_MODEL_NAME": "kimi-k2", "KIMI_MODEL_API_KEY": "sk-env"}, True),
        ({}, {"KIMI_MODEL_NAME": "kimi-k2"}, False),
        # Only kimi-cli reads a bare KIMI_API_KEY; Kimi Code ignores it.
        ({}, {"KIMI_API_KEY": "sk-env"}, False),
        # A keyring-stored login cannot be read here, so the run has to verify it.
        (
            {"config.toml": '[providers.p.oauth]\nstorage = "keyring"\nkey = "oauth/kimi-code"\n'},
            {},
            None,
        ),
        # Providers such as Bedrock authenticate outside config.toml.
        ({"config.toml": '[providers.p]\ntype = "bedrock"\n'}, {}, None),
        ({"config.toml": "not [valid toml"}, {}, None),
    ],
)
@patch("integrations.llm_cli.kimi.subprocess.run")
@patch("integrations.llm_cli.binary_resolver.shutil.which", return_value="/usr/bin/kimi")
def test_detect_kimi_code_auth_states(
    _mock_which: MagicMock,
    mock_run: MagicMock,
    tmp_path: Path,
    home_files: dict[str, str],
    env: dict[str, str],
    expected: bool | None,
) -> None:
    mock_run.side_effect = _version_only(_KIMI_CODE_VERSION)
    _write_home(tmp_path, home_files)

    with patch.dict(os.environ, {"KIMI_CODE_HOME": str(tmp_path), **env}, clear=True):
        probe = KimiAdapter().detect()

    assert probe.installed is True
    assert probe.logged_in is expected


@patch("integrations.llm_cli.kimi.subprocess.run")
@patch("integrations.llm_cli.binary_resolver.shutil.which", return_value="/usr/bin/kimi")
def test_doctor_detail_for_logged_out_kimi_code_names_the_login_command(
    _mock_which: MagicMock, mock_run: MagicMock, tmp_path: Path
) -> None:
    """``opensre doctor`` prints only the probe detail, so the detail carries the command."""
    mock_run.side_effect = _version_only(_KIMI_CODE_VERSION)

    with patch.dict(os.environ, {"KIMI_CODE_HOME": str(tmp_path)}, clear=True):
        state = check_cli_auth("kimi")

    assert state is not None
    assert state.logged_in is False
    assert "kimi login" in state.detail


@patch("integrations.llm_cli.kimi.subprocess.run")
@patch("integrations.llm_cli.binary_resolver.shutil.which", return_value="/usr/bin/kimi")
def test_detect_retired_kimi_cli_is_not_usable(_mock_which: MagicMock, mock_run: MagicMock) -> None:
    """kimi-cli 1.52.0 exits 0 with a notice for every command, prompts included."""
    mock_run.side_effect = _version_only(_RETIRED_VERSION)

    probe = KimiAdapter().detect()

    assert probe.installed is False
    assert probe.bin_path is None
    assert "kimi-cli 1.52.0 is retired" in probe.detail
    # ``opensre doctor`` prints only the probe detail, so the detail carries the command.
    assert KimiAdapter.install_hint in probe.detail


def _login_status_logged_in_proc() -> MagicMock:
    """Mock response for 'kimi login status' when logged in."""
    m = MagicMock()
    m.returncode = 0
    m.stdout = "You are logged in.\n"
    m.stderr = ""
    return m


@patch("integrations.llm_cli.kimi.subprocess.run")
@patch("integrations.llm_cli.binary_resolver.shutil.which")
def test_detect_path_binary_logged_in_env(mock_which: MagicMock, mock_run: MagicMock) -> None:
    mock_which.return_value = "/usr/bin/kimi"

    def side_effect(args: list[str], **kwargs: object) -> MagicMock:
        if len(args) >= 2 and args[1] == "--version":
            return _version_proc()
        elif len(args) >= 3 and args[1] == "login" and args[2] == "status":
            return _login_status_logged_in_proc()
        raise AssertionError(f"Unexpected call: {args}")

    mock_run.side_effect = side_effect
    with patch.dict(os.environ, {"KIMI_API_KEY": "sk-test"}, clear=False):
        probe = KimiAdapter().detect()

    assert probe.installed is True
    assert probe.logged_in is True
    assert probe.bin_path == "/usr/bin/kimi"
    assert probe.version == "1.40.0"


@patch("integrations.llm_cli.kimi.subprocess.run")
@patch("integrations.llm_cli.binary_resolver.shutil.which")
def test_detect_min_version_enforcement(mock_which: MagicMock, mock_run: MagicMock) -> None:
    mock_which.return_value = "/usr/bin/kimi"

    def side_effect(args: list[str], **kwargs: object) -> MagicMock:
        if len(args) >= 2 and args[1] == "--version":
            m = MagicMock()
            m.returncode = 0
            m.stdout = "kimi, version 1.39.0\n"
            m.stderr = ""
            return m
        elif len(args) >= 3 and args[1] == "login" and args[2] == "status":
            # When version is below minimum, login status might still succeed
            m = MagicMock()
            m.returncode = 0
            m.stdout = "You are logged in.\n"
            m.stderr = ""
            return m
        raise AssertionError(f"Unexpected call: {args}")

    mock_run.side_effect = side_effect

    with patch.dict(os.environ, {}, clear=True):
        probe = KimiAdapter().detect()

    assert probe.installed is True
    assert probe.version == "1.39.0"
    # ``uv tool upgrade kimi-cli`` now installs the retired 1.52.0 build.
    assert "below tested minimum 1.40.0" in probe.detail
    assert KimiAdapter.install_hint in probe.detail
    assert "uv tool upgrade" not in probe.detail


@patch("integrations.llm_cli.kimi.pathlib.Path.exists", return_value=False)
@patch("integrations.llm_cli.kimi.subprocess.run")
@patch("integrations.llm_cli.binary_resolver.shutil.which")
def test_detect_missing_config_not_logged_in(
    mock_which: MagicMock, mock_run: MagicMock, _mock_exists: MagicMock
) -> None:
    mock_which.return_value = "/usr/bin/kimi"

    def side_effect(args: list[str], **kwargs: object) -> MagicMock:
        if len(args) >= 2 and args[1] == "--version":
            return _version_proc()
        elif len(args) >= 3 and args[1] == "login" and args[2] == "status":
            # Not logged in case
            m = MagicMock()
            m.returncode = 1
            m.stdout = ""
            m.stderr = "Not logged in."
            return m
        raise AssertionError(f"Unexpected call: {args}")

    mock_run.side_effect = side_effect

    with patch.dict(os.environ, {}, clear=True):
        probe = KimiAdapter().detect()

    assert probe.installed is True
    assert probe.logged_in is False


@patch("integrations.llm_cli.kimi.subprocess.run")
@patch("integrations.llm_cli.binary_resolver.shutil.which")
def test_detect_login_status_not_logged_in_uses_api_key_fallback(
    mock_which: MagicMock, mock_run: MagicMock
) -> None:
    """When kimi login status reports not logged in, check KIMI_API_KEY fallback."""
    mock_which.return_value = "/usr/bin/kimi"

    def side_effect(args: list[str], **kwargs: object) -> MagicMock:
        if len(args) >= 2 and args[1] == "--version":
            return _version_proc()
        if len(args) >= 3 and args[1] == "login" and args[2] == "status":
            m = MagicMock()
            m.returncode = 1
            m.stdout = ""
            m.stderr = "Not logged in."
            return m
        raise AssertionError(f"Unexpected call: {args}")

    mock_run.side_effect = side_effect

    with patch.dict(os.environ, {"KIMI_API_KEY": "  sk-test  "}, clear=True):
        probe = KimiAdapter().detect()

    assert probe.installed is True
    assert probe.logged_in is True
    assert "KIMI_API_KEY" in probe.detail
    assert mock_run.call_args_list[0].args[0] == ["/usr/bin/kimi", "--version"]
    assert mock_run.call_args_list[1].args[0] == ["/usr/bin/kimi", "login", "status"]


@patch("integrations.llm_cli.kimi.pathlib.Path.read_text")
@patch("integrations.llm_cli.kimi.pathlib.Path.exists", return_value=True)
@patch("integrations.llm_cli.kimi.subprocess.run")
@patch("integrations.llm_cli.binary_resolver.shutil.which")
def test_detect_login_status_unavailable_uses_config_fallback(
    mock_which: MagicMock,
    mock_run: MagicMock,
    _mock_exists: MagicMock,
    mock_read_text: MagicMock,
) -> None:
    mock_which.return_value = "/usr/bin/kimi"
    mock_read_text.return_value = '[providers.moonshot]\napi_key = "sk-config"\n'

    def side_effect(args: list[str], **kwargs: object) -> MagicMock:
        if len(args) >= 2 and args[1] == "--version":
            return _version_proc()
        if len(args) >= 3 and args[1] == "login" and args[2] == "status":
            m = MagicMock()
            m.returncode = 2
            m.stdout = ""
            m.stderr = "unknown command: login"
            return m
        raise AssertionError(f"Unexpected call: {args}")

    mock_run.side_effect = side_effect

    with patch.dict(os.environ, {}, clear=True):
        probe = KimiAdapter().detect()

    assert probe.installed is True
    assert probe.logged_in is True
    assert "config.toml" in probe.detail


@patch("integrations.llm_cli.kimi._kimi_cli", return_value=_KimiCli.LEGACY)
@patch(
    "integrations.llm_cli.binary_resolver.shutil.which",
    return_value="/usr/bin/kimi",
)
def test_build_adds_model_flag_and_yolo(mock_which: MagicMock, _mock_cli: MagicMock) -> None:
    inv = KimiAdapter().build(prompt="p", model="kimi-k2.5", workspace="")
    assert inv.stdin == "p"
    assert "--yolo" in inv.argv
    assert "--print" in inv.argv
    assert "-m" in inv.argv
    idx = inv.argv.index("-m")
    assert inv.argv[idx + 1] == "kimi-k2.5"
    mock_which.assert_called()


@patch("integrations.llm_cli.kimi._kimi_cli", return_value=_KimiCli.KIMI_CODE)
@patch("integrations.llm_cli.binary_resolver.shutil.which", return_value="/usr/bin/kimi")
def test_build_kimi_code_passes_the_prompt_as_the_option_value(
    _mock_which: MagicMock, _mock_cli: MagicMock
) -> None:
    """Kimi Code rejects ``--print``, ``-w`` and ``--prompt`` with ``--yolo``, and reads no stdin."""
    inv = KimiAdapter().build(prompt="-starts with a dash", model="kimi-code/k3", workspace="/ws")

    assert inv.argv == (
        "/usr/bin/kimi",
        "-p",
        "-starts with a dash",
        "--output-format",
        "stream-json",
        "-m",
        "kimi-code/k3",
    )
    assert inv.stdin is None
    assert inv.cwd == "/ws"


def test_parse_kimi_code_returns_the_final_assistant_message() -> None:
    """Text mode decorates the answer (a bullet, indented lines), so the records are parsed."""
    adapter = KimiAdapter()

    assert adapter.parse(stdout=_STREAM_JSON_RECORDS, stderr="", returncode=0) == _FINAL_ANSWER
    with pytest.raises(RuntimeError, match="empty output"):
        adapter.parse(stdout=_STREAM_JSON_RECORDS.splitlines()[0], stderr="", returncode=0)


# Kimi Code 0.38.0 with ``KIMI_CODE_LEGACY_FLAG`` set uses its older print path, which
# writes no opening version record.
_STREAM_JSON_RECORDS_WITHOUT_VERSION = "".join(_STREAM_JSON_RECORDS.splitlines(keepends=True)[1:])
# A tool call as OpenSRE asks a CLI model to write it; kimi-cli prints it as the plain answer.
_PLAIN_TOOL_CALL = '{"tool_calls": [{"id": "c1", "name": "list_files", "input": {"path": "."}}]}'
# Plain kimi-cli answers that look like one of Kimi Code's records.
_PLAIN_JSON_WITH_A_ROLE = '{"role": "admin", "name": "Alice"}'
_PLAIN_JSON_LIKE_AN_ASSISTANT_RECORD = '{"role": "assistant", "content": "x"}'


@pytest.mark.parametrize("installed_now", [_KimiCli.KIMI_CODE, _KimiCli.LEGACY])
@pytest.mark.parametrize(
    ("stdout", "expected"),
    [
        (_STREAM_JSON_RECORDS, _FINAL_ANSWER),
        (_STREAM_JSON_RECORDS_WITHOUT_VERSION, _FINAL_ANSWER),
        ("  hello world  \n", "hello world"),
        (_PLAIN_TOOL_CALL + "\n", _PLAIN_TOOL_CALL),
        (_PLAIN_JSON_WITH_A_ROLE + "\n", _PLAIN_JSON_WITH_A_ROLE),
        (_PLAIN_JSON_LIKE_AN_ASSISTANT_RECORD + "\n", _PLAIN_JSON_LIKE_AN_ASSISTANT_RECORD),
    ],
)
@patch("integrations.llm_cli.binary_resolver.shutil.which", return_value="/usr/bin/kimi")
def test_parse_reads_the_output_of_the_cli_that_ran_not_the_one_installed_now(
    _mock_which: MagicMock, stdout: str, expected: str, installed_now: _KimiCli
) -> None:
    """The ``kimi`` binary can be replaced by the other CLI while a prompt runs."""
    with patch("integrations.llm_cli.kimi._kimi_cli", return_value=installed_now):
        assert KimiAdapter().parse(stdout=stdout, stderr="", returncode=0) == expected


def _stream_kimi_code_run(mock_run: MagicMock) -> list[str]:
    """Send a prompt through the runner to a fake Kimi Code subprocess that prints records."""
    mock_run.return_value = MagicMock(returncode=0, stdout=_STREAM_JSON_RECORDS, stderr="")
    adapter = KimiAdapter()
    probe = CLIProbe(
        installed=True, version="2.9.1", logged_in=True, bin_path="/usr/bin/kimi", detail="ok"
    )
    with (
        patch.object(adapter, "detect", return_value=probe),
        patch("infrastructure.safety.guardrails.evaluator.get_guardrail_evaluator") as guardrails,
    ):
        guardrails.return_value.is_active = False
        return list(CLIBackedLLMClient(adapter, model=None, max_tokens=64).invoke_stream("hi"))


@patch("integrations.llm_cli.runner.subprocess.run")
@patch("integrations.llm_cli.kimi._kimi_cli", return_value=_KimiCli.KIMI_CODE)
@patch("integrations.llm_cli.binary_resolver.shutil.which", return_value="/usr/bin/kimi")
def test_streaming_a_kimi_code_run_yields_the_answer_not_its_records(
    _mock_which: MagicMock, _mock_cli: MagicMock, mock_run: MagicMock
) -> None:
    assert _stream_kimi_code_run(mock_run) == [_FINAL_ANSWER]


@patch("integrations.llm_cli.runner.subprocess.run")
@patch("integrations.llm_cli.kimi._kimi_cli", return_value=_KimiCli.KIMI_CODE)
@patch("integrations.llm_cli.binary_resolver.shutil.which", return_value="/usr/bin/kimi")
def test_kimi_code_run_receives_the_key_variable_its_provider_names(
    _mock_which: MagicMock, _mock_cli: MagicMock, mock_run: MagicMock, tmp_path: Path
) -> None:
    """Only ``KIMI_*`` variables reach CLI subprocesses, but ``api_key_env`` may name any."""
    _write_home(tmp_path, {"config.toml": '[providers.p]\napi_key_env = "MY_KIMI_KEY"\n'})
    env = {"KIMI_CODE_HOME": str(tmp_path), "MY_KIMI_KEY": "sk-env", "OPENAI_API_KEY": "sk-openai"}

    with patch.dict(os.environ, env, clear=True):
        _stream_kimi_code_run(mock_run)

    child_env = mock_run.call_args.kwargs["env"]
    assert child_env["MY_KIMI_KEY"] == "sk-env"
    assert "OPENAI_API_KEY" not in child_env


@patch("integrations.llm_cli.kimi._kimi_cli", return_value=_KimiCli.RETIRED)
@patch("integrations.llm_cli.binary_resolver.shutil.which", return_value="/usr/bin/kimi")
def test_build_refuses_the_retired_kimi_cli(_mock_which: MagicMock, _mock_cli: MagicMock) -> None:
    with pytest.raises(RuntimeError, match="retired"):
        KimiAdapter().build(prompt="p", model=None, workspace="")


@patch("integrations.llm_cli.kimi.run_version_probe")
def test_replacing_the_binary_switches_the_invocation(
    mock_version: MagicMock, tmp_path: Path
) -> None:
    """A long-lived process must not keep kimi-cli flags after Kimi Code replaces it."""
    binary = write_fake_runnable_cli_bin(tmp_path, "kimi")
    mock_version.side_effect = [(_LEGACY_VERSION, None), (_KIMI_CODE_VERSION, None)]

    assert _kimi_cli(str(binary)) is _KimiCli.LEGACY
    assert _kimi_cli(str(binary)) is _KimiCli.LEGACY
    assert mock_version.call_count == 1

    binary.write_bytes(b"replaced by another install")
    assert _kimi_cli(str(binary)) is _KimiCli.KIMI_CODE


def test_kimi_cli_registry_entry() -> None:
    from integrations.llm_cli.registry import get_cli_provider_registration

    reg = get_cli_provider_registration("kimi")
    assert reg is not None
    assert reg.model_env_key == "KIMI_MODEL"
    assert reg.adapter_factory().name == "kimi"


@patch("integrations.llm_cli.runner.subprocess.run")
def test_cli_backed_client_invoke_forwards_kimi_env(mock_run: MagicMock) -> None:
    from integrations.llm_cli.kimi import KimiAdapter
    from integrations.llm_cli.runner import CLIBackedLLMClient

    mock_adapter = MagicMock(spec=KimiAdapter)
    mock_adapter.name = "kimi"
    mock_adapter.detect.return_value = MagicMock(
        installed=True,
        bin_path="/usr/bin/kimi",
        logged_in=True,
        detail="ok",
    )
    mock_adapter.build.return_value = MagicMock(
        argv=["/usr/bin/kimi", "--print", "--yolo"],
        stdin="hello",
        cwd="/tmp",
        env=None,
        timeout_sec=30.0,
    )
    mock_adapter.parse.return_value = "answer"
    mock_adapter.explain_failure.return_value = "fail"

    mock_run.return_value = MagicMock(returncode=0, stdout="answer\n", stderr="")

    with (
        patch("infrastructure.safety.guardrails.evaluator.get_guardrail_evaluator") as gr,
        patch.dict(
            os.environ,
            {
                "KIMI_API_KEY": "sk-kimi",
                "KIMI_BASE_URL": "https://custom.kimi.com",
                "OPENAI_API_KEY": "sk-openai",
            },
            clear=False,
        ),
    ):
        gr.return_value.is_active = False
        client = CLIBackedLLMClient(mock_adapter, model="kimi-k2.5", max_tokens=256)
        resp = client.invoke("hello")

    assert resp.content == "answer"
    env = mock_run.call_args.kwargs["env"]
    assert env["KIMI_API_KEY"] == "sk-kimi"
    assert env["KIMI_BASE_URL"] == "https://custom.kimi.com"
    assert "OPENAI_API_KEY" not in env


@patch("integrations.llm_cli.runner.time.sleep")
@patch("integrations.llm_cli.runner.subprocess.run")
def test_cli_backed_client_retries_on_ex_tempfail(
    mock_run: MagicMock, mock_sleep: MagicMock
) -> None:
    """EX_TEMPFAIL (75) should be retried; on final success returns the answer."""
    from integrations.llm_cli.kimi import KimiAdapter
    from integrations.llm_cli.runner import CLIBackedLLMClient

    mock_adapter = MagicMock(spec=KimiAdapter)
    mock_adapter.name = "kimi"
    mock_adapter.detect.return_value = MagicMock(
        installed=True,
        bin_path="/usr/bin/kimi",
        logged_in=True,
        detail="ok",
    )
    mock_adapter.build.return_value = MagicMock(
        argv=["/usr/bin/kimi", "--print", "--yolo"],
        stdin="hello",
        cwd="/tmp",
        env=None,
        timeout_sec=30.0,
    )
    mock_adapter.parse.return_value = "answer"
    mock_adapter.explain_failure.return_value = (
        "kimi exited with code 75. To resume this session: kimi -r abc"
    )

    tempfail = MagicMock(returncode=75, stdout="To resume this session: kimi -r abc", stderr="")
    success = MagicMock(returncode=0, stdout="answer\n", stderr="")
    mock_run.side_effect = [tempfail, success]

    with patch("infrastructure.safety.guardrails.evaluator.get_guardrail_evaluator") as gr:
        gr.return_value.is_active = False
        client = CLIBackedLLMClient(mock_adapter, model="kimi-k2.5", max_tokens=256)
        resp = client.invoke("hello")

    assert resp.content == "answer"
    assert mock_run.call_count == 2
    mock_sleep.assert_called_once()


@patch("integrations.llm_cli.runner.time.sleep")
@patch("integrations.llm_cli.runner.subprocess.run")
def test_cli_backed_client_raises_after_all_tempfail_retries(
    mock_run: MagicMock, mock_sleep: MagicMock
) -> None:
    """EX_TEMPFAIL (75) exhausting all retries raises RuntimeError."""
    import pytest

    from integrations.llm_cli.kimi import KimiAdapter
    from integrations.llm_cli.runner import _TEMPFAIL_MAX_RETRIES, CLIBackedLLMClient

    mock_adapter = MagicMock(spec=KimiAdapter)
    mock_adapter.name = "kimi"
    mock_adapter.detect.return_value = MagicMock(
        installed=True,
        bin_path="/usr/bin/kimi",
        logged_in=True,
        detail="ok",
    )
    mock_adapter.build.return_value = MagicMock(
        argv=["/usr/bin/kimi", "--print", "--yolo"],
        stdin="hello",
        cwd="/tmp",
        env=None,
        timeout_sec=30.0,
    )
    mock_adapter.explain_failure.return_value = (
        "kimi exited with code 75. To resume this session: kimi -r abc"
    )

    tempfail = MagicMock(returncode=75, stdout="To resume this session: kimi -r abc", stderr="")
    mock_run.side_effect = [tempfail] * (_TEMPFAIL_MAX_RETRIES + 1)

    with patch("infrastructure.safety.guardrails.evaluator.get_guardrail_evaluator") as gr:
        gr.return_value.is_active = False
        client = CLIBackedLLMClient(mock_adapter, model="kimi-k2.5", max_tokens=256)
        with pytest.raises(RuntimeError):
            client.invoke("hello")

    assert mock_run.call_count == _TEMPFAIL_MAX_RETRIES + 1
    assert mock_sleep.call_count == _TEMPFAIL_MAX_RETRIES


def test_parse_and_explain_failure() -> None:
    adapter = KimiAdapter()

    # Test parse
    assert adapter.parse(stdout="  hello world  \n", stderr="", returncode=0) == "hello world"

    import pytest

    with pytest.raises(RuntimeError, match="empty output"):
        adapter.parse(stdout="  ", stderr="", returncode=0)

    # Test explain_failure: Auth error
    fail_auth = adapter.explain_failure(stdout="LLM not set", stderr="", returncode=1)
    assert "Not logged in" in fail_auth
    assert "kimi login" in fail_auth

    fail_401 = adapter.explain_failure(stdout="", stderr="Error code: 401", returncode=1)
    assert "API key invalid" in fail_401

    fail_expired_login = adapter.explain_failure(
        stdout="",
        stderr=(
            "kimi version 0.38.0\n"
            "error: failed to run prompt: internal: The provided authorization grant is invalid\n"
        ),
        returncode=1,
    )
    assert "Kimi login expired or was revoked. Re-authenticate: kimi login" in fail_expired_login

    # Test explain_failure: generic error
    fail_generic = adapter.explain_failure(stdout="", stderr="some error", returncode=1)
    assert "kimi exited with code 1" in fail_generic
    assert "some error" in fail_generic

    # Test explain_failure: empty output with code 0
    fail_empty = adapter.explain_failure(stdout="", stderr="", returncode=0)
    assert fail_empty == "kimi returned no output"


@patch("integrations.llm_cli.runner.subprocess.run")
def test_cli_backed_client_exit_75_raises_cli_timeout_error(mock_run: MagicMock) -> None:
    """Exit code 75 (EX_TEMPFAIL) must raise CLITimeoutError, not RuntimeError.

    Sentry ignores CLITimeoutError so transient kimi failures do not create
    spurious bug reports.
    """
    import pytest

    from integrations.llm_cli.kimi import KimiAdapter
    from integrations.llm_cli.runner import CLIBackedLLMClient, CLITimeoutError

    mock_adapter = MagicMock(spec=KimiAdapter)
    mock_adapter.name = "kimi"
    mock_adapter.detect.return_value = MagicMock(
        installed=True, bin_path="/usr/bin/kimi", logged_in=True, detail="ok"
    )
    mock_adapter.build.return_value = MagicMock(
        argv=["/usr/bin/kimi", "--print", "--yolo"],
        stdin="hello",
        cwd="/tmp",
        env=None,
        timeout_sec=30.0,
    )
    mock_run.return_value = MagicMock(returncode=75, stdout="", stderr="rate limit")

    with patch("infrastructure.safety.guardrails.evaluator.get_guardrail_evaluator") as gr:
        gr.return_value.is_active = False
        client = CLIBackedLLMClient(mock_adapter, model="kimi-k2.5", max_tokens=256)
        with pytest.raises(CLITimeoutError, match="exit 75"):
            client.invoke("hello")
