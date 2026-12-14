"""Kimi Code CLI adapter (``kimi -p``, non-interactive).

Kimi Code owns OAuth login, token storage and refresh, and subscription quota.
OpenSRE starts that login flow and invokes the authenticated CLI.
"""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import tomllib

from config.constants.coding_agent import (
    KIMI_CODE_HOME_ENV,
    KIMI_MODEL_API_KEY_ENV,
    KIMI_MODEL_NAME_ENV,
)
from integrations.llm_cli.base import CLIInvocation, CLIProbe
from integrations.llm_cli.binary_resolver import (
    candidate_binary_names as _candidate_binary_names,
)
from integrations.llm_cli.binary_resolver import (
    default_cli_fallback_paths as _default_cli_fallback_paths,
)
from integrations.llm_cli.binary_resolver import resolve_cli_binary
from integrations.llm_cli.constants import DEFAULT_EXEC_TIMEOUT_SEC
from integrations.llm_cli.env_overrides import (
    KIMI_CLI_ENV_PREFIXES,
    nonempty_env_values,
    prefixed_env_values,
)
from integrations.llm_cli.output import require_nonempty_output
from integrations.llm_cli.probe_utils import run_version_probe
from integrations.llm_cli.semver_utils import parse_semver_three_part
from integrations.llm_cli.subprocess_env import build_cli_subprocess_env

# A cold Kimi Code start can initialize its config and Node compile cache.
_PROBE_TIMEOUT_SEC = 10.0
_INSTALL_HINT = "npm i -g @moonshot-ai/kimi-code"
#: ``opensre doctor`` prints only a probe detail, so the detail carries the command.
_KIMI_CODE_NOT_LOGGED_IN = "Not logged in. Run: kimi login"


def _kimi_code_home() -> pathlib.Path:
    override = os.environ.get(KIMI_CODE_HOME_ENV, "").strip()
    return pathlib.Path(override).expanduser() if override else pathlib.Path.home() / ".kimi-code"


def _kimi_code_providers(home: pathlib.Path) -> list[dict[str, object]]:
    """Provider tables of Kimi Code's ``config.toml``; ``OSError``/``ValueError`` if unreadable."""
    config = tomllib.loads((home / "config.toml").read_text(encoding="utf-8"))
    providers = config.get("providers")
    if not isinstance(providers, dict):
        return []
    return [provider for provider in providers.values() if isinstance(provider, dict)]


def _api_key_env_values() -> dict[str, str]:
    """Process variables that providers name as their key (``api_key_env``), for the run.

    A provider may name any variable, and only ``KIMI_*`` ones reach a CLI
    subprocess by default.
    """
    try:
        providers = _kimi_code_providers(_kimi_code_home())
    except (OSError, ValueError):
        return {}
    names = (str(provider.get("api_key_env") or "").strip() for provider in providers)
    return nonempty_env_values(tuple(name for name in names if name))


def _kimi_env() -> dict[str, str]:
    """``KIMI_*`` variables plus the provider key variables, for the Kimi subprocess only."""
    return {**prefixed_env_values(KIMI_CLI_ENV_PREFIXES), **_api_key_env_values()}


def _env_is_set(name: str) -> bool:
    return bool(os.environ.get(name, "").strip())


def _provider_has_api_key(provider: dict[str, object]) -> bool:
    """Whether a ``config.toml`` provider names a key in one of the places Kimi Code reads."""
    if str(provider.get("api_key") or "").strip():
        return True
    key_env = str(provider.get("api_key_env") or "").strip()
    if key_env and _env_is_set(key_env):
        return True
    env_table = provider.get("env")
    return isinstance(env_table, dict) and any(
        str(name).endswith("_API_KEY") and str(value or "").strip()
        for name, value in env_table.items()
    )


def _login_token_path(home: pathlib.Path, provider: dict[str, object]) -> pathlib.Path | None:
    """The file where ``kimi login`` keeps this provider's token, if it keeps one in a file.

    The provider names it as ``oauth.key = "oauth/<name>"`` for ``credentials/<name>.json``.
    """
    oauth = provider.get("oauth")
    if not isinstance(oauth, dict) or oauth.get("storage") != "file":
        return None
    name = str(oauth.get("key") or "").removeprefix("oauth/")
    if not name or "/" in name:
        return None
    return home / "credentials" / f"{name}.json"


def _holds_login_token(path: pathlib.Path) -> bool:
    """Kimi Code keeps a rejected login on disk as a token file with an empty ``access_token``."""
    try:
        token = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(token, dict) and bool(str(token.get("access_token") or "").strip())


def _check_kimi_code_auth() -> tuple[bool | None, str]:
    """Kimi Code auth from its environment model, then the providers in ``config.toml``.

    Kimi Code has no auth-status command. A credential kept where this cannot
    read it (the system keyring, a cloud provider's own chain) yields ``None``
    so the run verifies it.
    """
    if _env_is_set(KIMI_MODEL_NAME_ENV) and _env_is_set(KIMI_MODEL_API_KEY_ENV):
        return True, f"Authenticated via {KIMI_MODEL_API_KEY_ENV} environment variable."

    home = _kimi_code_home()
    try:
        providers = _kimi_code_providers(home)
    except FileNotFoundError:
        return False, _KIMI_CODE_NOT_LOGGED_IN
    except (OSError, ValueError) as exc:
        return None, f"Could not read {home / 'config.toml'}: {exc}"

    token_paths = [_login_token_path(home, provider) for provider in providers]
    if any(path is not None and _holds_login_token(path) for path in token_paths):
        return (
            True,
            "Authenticated via Kimi Code OAuth. Kimi Code manages subscription quota and token refresh.",
        )
    if any(_provider_has_api_key(provider) for provider in providers):
        return True, "Authenticated via an API key in config.toml."
    if all(path is not None for path in token_paths):
        return False, _KIMI_CODE_NOT_LOGGED_IN
    return None, "Could not confirm Kimi credentials from config.toml; the run will verify them."


def _final_assistant_message(stdout: str) -> str:
    """The answer in Kimi Code's ``stream-json`` output: one JSON record per line.

    Each model step is an ``assistant`` record, between ``meta`` and ``tool``
    records; the last one that carries text is the answer.
    """
    answer = ""
    for line in stdout.splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if not isinstance(record, dict) or record.get("role") != "assistant":
            continue
        content = record.get("content")
        if isinstance(content, str) and content.strip():
            answer = content
    return answer


def _fallback_kimi_paths() -> list[str]:
    """Common Kimi Code install locations, including its own installer directory."""
    paths = _default_cli_fallback_paths("kimi")
    install_dir = pathlib.Path.home() / ".kimi-code" / "bin"
    paths.extend(str(install_dir / name) for name in _candidate_binary_names("kimi"))
    return paths


class KimiAdapter:
    """Non-interactive Kimi Code CLI (``kimi -p`` with JSON records)."""

    name = "kimi"
    binary_env_key = "KIMI_BIN"
    install_hint = _INSTALL_HINT
    auth_hint = "Run: kimi login for OAuth subscription, or configure an API key"
    min_version: str | None = None
    default_exec_timeout_sec = DEFAULT_EXEC_TIMEOUT_SEC

    def _resolve_binary(self) -> str | None:
        return resolve_cli_binary(
            explicit_env_key="KIMI_BIN",
            binary_names=_candidate_binary_names("kimi"),
            fallback_paths=_fallback_kimi_paths,
        )

    def _probe_binary(self, binary_path: str) -> CLIProbe:
        version_output, version_error = run_version_probe(
            binary_path,
            timeout_sec=_PROBE_TIMEOUT_SEC,
        )
        if version_error:
            return CLIProbe(
                installed=False,
                version=None,
                logged_in=None,
                bin_path=None,
                detail=version_error,
            )

        version = parse_semver_three_part(version_output or "")
        logged_in, detail = _check_kimi_code_auth()
        return CLIProbe(
            installed=True,
            version=version,
            logged_in=logged_in,
            bin_path=binary_path,
            detail=detail,
        )

    def detect(self) -> CLIProbe:
        binary = self._resolve_binary()
        if not binary:
            return CLIProbe(
                installed=False,
                version=None,
                logged_in=None,
                bin_path=None,
                detail=f"Kimi Code CLI not found. Install with `{_INSTALL_HINT}`.",
            )
        return self._probe_binary(binary)

    def login(self) -> None:
        """Run Kimi Code's OAuth device flow with the user's terminal attached."""
        binary = self._resolve_binary()
        if not binary:
            raise RuntimeError(
                f"Kimi Code CLI not found. Install with `{_INSTALL_HINT}` or set KIMI_BIN."
            )
        try:
            proc = subprocess.run(
                [binary, "login"],
                check=False,
                env=build_cli_subprocess_env(_kimi_env()),
            )
        except OSError as exc:
            raise RuntimeError(f"Could not start Kimi Code OAuth login: {exc}") from exc
        if proc.returncode != 0:
            raise RuntimeError("Kimi Code OAuth login did not complete. Run `kimi login` to retry.")

    def build(
        self,
        *,
        prompt: str,
        model: str | None,
        workspace: str,
        reasoning_effort: str | None = None,
    ) -> CLIInvocation:
        _ = reasoning_effort
        binary = self._resolve_binary()
        if not binary:
            raise RuntimeError(
                f"Kimi Code CLI not found. Install with `{_INSTALL_HINT}` or set KIMI_BIN."
            )

        ws = workspace or os.getcwd()
        # Prompt mode already runs unattended and rejects --yolo. It reads the
        # prompt only from the option value and works in the process cwd. Its
        # text output decorates the answer, so ask for JSON records.
        argv = [binary, "-p", prompt, "--output-format", "stream-json"]
        env = _kimi_env() or None

        resolved_model = (model or "").strip()
        if resolved_model:
            argv.extend(["-m", resolved_model])

        return CLIInvocation(
            argv=tuple(argv),
            stdin=None,
            cwd=ws,
            env=env,
            timeout_sec=self.default_exec_timeout_sec,
        )

    def parse(self, *, stdout: str, stderr: str, returncode: int) -> str:
        answer = _final_assistant_message(stdout)
        return require_nonempty_output(answer, stderr, returncode, self.explain_failure)

    def explain_failure(self, *, stdout: str, stderr: str, returncode: int) -> str:
        from integrations.llm_cli.failure_explain import explain_cli_failure

        err = (stderr or "").strip()
        out = (stdout or "").strip()
        if returncode == 0 and not err and not out:
            return "kimi returned no output"

        extra: tuple[str, ...] = ()
        if "LLM not set" in err or "LLM not set" in out:
            extra = ("Not logged in or model unavailable. Run: kimi login",)
        elif "Error code: 401" in err or "Error code: 401" in out:
            extra = ("API key invalid or expired. Re-authenticate: kimi login",)
        elif "authorization grant is invalid" in err:
            extra = ("Kimi login expired or was revoked. Re-authenticate: kimi login",)

        return explain_cli_failure(
            exit_label="kimi",
            stdout=stdout,
            stderr=stderr,
            returncode=returncode,
            extra_messages=extra,
        )
