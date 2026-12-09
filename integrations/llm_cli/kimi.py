"""Kimi CLI adapter (``kimi -p``, non-interactive).

Two CLIs install a ``kimi`` binary: Kimi Code (``@moonshot-ai/kimi-code``) and the
retired Python ``kimi-cli`` it replaced. Their one-shot flags and auth stores
differ, so the adapter classifies the binary from its ``--version`` banner.
"""

from __future__ import annotations

import json
import logging
import os
import pathlib
import re
import subprocess
import sys
import tomllib
from enum import StrEnum
from functools import lru_cache

from config.constants.coding_agent import (
    KIMI_CODE_HOME_ENV,
    KIMI_MODEL_API_KEY_ENV,
    KIMI_MODEL_NAME_ENV,
)
from integrations._validation_helpers import report_validation_failure
from integrations.llm_cli.base import CLIInvocation, CLIProbe
from integrations.llm_cli.binary_resolver import (
    candidate_binary_names as _candidate_binary_names,
)
from integrations.llm_cli.binary_resolver import (
    default_cli_fallback_paths as _default_cli_fallback_paths,
)
from integrations.llm_cli.binary_resolver import resolve_cli_binary
from integrations.llm_cli.constants import DEFAULT_EXEC_TIMEOUT_SEC
from integrations.llm_cli.env_overrides import nonempty_env_values
from integrations.llm_cli.output import require_nonempty_output
from integrations.llm_cli.probe_utils import run_version_probe
from integrations.llm_cli.semver_utils import parse_semver_three_part, semver_to_tuple

logger = logging.getLogger(__name__)

_PROBE_TIMEOUT_SEC = 3.0
_INSTALL_HINT = "npm i -g @moonshot-ai/kimi-code"
#: ``opensre doctor`` prints only a probe detail, so the detail carries the command.
_KIMI_CODE_NOT_LOGGED_IN = "Not logged in. Run: kimi login"
_LEGACY_MIN_VERSION = "1.40.0"
#: First kimi-cli release that answers every command with a retirement notice and exit 0.
_LEGACY_RETIRED_VERSION = "1.52.0"
#: kimi-cli prints a click banner (``kimi, version 1.51.0``); Kimi Code prints a bare version.
_LEGACY_VERSION_BANNER = re.compile(r",\s*version\s+(\d+\.\d+\.\d+)")


class _KimiCli(StrEnum):
    """Which CLI the resolved ``kimi`` binary is."""

    KIMI_CODE = "kimi-code"
    LEGACY = "kimi-cli"
    RETIRED = "kimi-cli-retired"


def _classify_kimi_cli(version_output: str) -> _KimiCli:
    """Classify a ``kimi --version`` banner; anything but kimi-cli's is Kimi Code."""
    banner = _LEGACY_VERSION_BANNER.search(version_output)
    if banner is None:
        return _KimiCli.KIMI_CODE
    if semver_to_tuple(banner.group(1)) >= semver_to_tuple(_LEGACY_RETIRED_VERSION):
        return _KimiCli.RETIRED
    return _KimiCli.LEGACY


@lru_cache(maxsize=8)
def _probe_kimi_cli(binary_path: str, _mtime_ns: int, _size: int) -> _KimiCli:
    version_output, version_error = run_version_probe(binary_path, timeout_sec=_PROBE_TIMEOUT_SEC)
    if version_error:
        raise RuntimeError(version_error)
    return _classify_kimi_cli(version_output or "")


def _kimi_cli(binary_path: str) -> _KimiCli:
    """Classify *binary_path*, asking it again only after the file is replaced."""
    try:
        stat = os.stat(binary_path)
    except OSError as exc:
        raise RuntimeError(f"Kimi CLI is not runnable: `{binary_path}` ({exc})") from exc
    return _probe_kimi_cli(binary_path, stat.st_mtime_ns, stat.st_size)


def _retired_detail(version: str | None) -> str:
    name = f"kimi-cli {version}" if version else "This kimi-cli"
    return f"{name} is retired and only prints a notice. Install Kimi Code CLI: {_INSTALL_HINT}"


def _classify_kimi_login_status(
    returncode: int, stdout: str, stderr: str
) -> tuple[bool | None, str]:
    """Classify Kimi login status output, following the Codex pattern."""
    # Handle None values (defensive against subprocess edge cases)
    stdout = stdout or ""
    stderr = stderr or ""
    text = (stdout + "\n" + stderr).lower()

    # Negative phrases first to avoid substring false-positives
    if "not logged in" in text or "no credentials" in text or "unauthorized" in text:
        return False, "Not logged in. Run: kimi login"
    if returncode == 0 and ("logged in" in text or "authenticated" in text):
        return True, (stdout.strip() or stderr.strip() or "Authenticated.").splitlines()[0]
    if "expired" in text or ("invalid" in text and "token" in text):
        return False, "Session expired. Re-authenticate: kimi login"
    if "rate limit" in text or "quota" in text:
        return True, "Authenticated but rate-limited; try again later."
    if "network" in text or "unreachable" in text or "dns" in text or "connection refused" in text:
        return None, "Network error while checking auth; will retry at invocation."
    if returncode != 0:
        tail = (stderr or stdout).strip()[:200]
        return (
            None,
            f"Auth status unclear (exit {returncode}): {tail}"
            if tail
            else f"Auth status unclear (exit {returncode}).",
        )
    return None, "Auth status unknown."


def _check_kimi_auth_fallback() -> tuple[bool | None, str]:
    """Fallback auth check: KIMI_API_KEY env var, then config.toml."""
    # First try KIMI_API_KEY environment variable
    if os.environ.get("KIMI_API_KEY", "").strip():
        return True, "Authenticated via KIMI_API_KEY environment variable."

    # Then try config.toml
    share_dir = os.environ.get("KIMI_SHARE_DIR", "~/.kimi")
    config_path = pathlib.Path(os.path.expanduser(share_dir)) / "config.toml"

    if not config_path.exists():
        return False, "Not logged in. Run: kimi login"

    try:
        content = config_path.read_text(encoding="utf-8")
        config = tomllib.loads(content)
        providers = config.get("providers", {})
        if providers:
            for prov in providers.values():
                if str(prov.get("api_key", "")).strip():
                    return True, "Authenticated via config.toml."
        return False, "No API key configured. Run: kimi login"
    except Exception as e:
        report_validation_failure(
            e,
            logger=logger,
            integration="kimi",
            method="_check_kimi_auth_fallback",
        )
        return None, f"Could not verify auth status: {e}"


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

    Kimi Code has no auth-status command, and unlike kimi-cli it ignores a bare
    ``KIMI_API_KEY``. A credential kept where this cannot read it (the system
    keyring, a cloud provider's own chain) yields ``None`` so the run verifies it.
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
        return True, "Authenticated via kimi login."
    if any(_provider_has_api_key(provider) for provider in providers):
        return True, "Authenticated via an API key in config.toml."
    if all(path is not None for path in token_paths):
        return False, _KIMI_CODE_NOT_LOGGED_IN
    return None, "Could not confirm Kimi credentials from config.toml; the run will verify them."


def _is_meta_record(line: str, record_type: str) -> bool:
    try:
        record = json.loads(line)
    except ValueError:
        return False
    return (
        isinstance(record, dict)
        and record.get("role") == "meta"
        and record.get("type") == record_type
    )


def _is_stream_json(stdout: str) -> bool:
    """Whether *stdout* is Kimi Code's ``stream-json`` output, not kimi-cli's plain answer.

    A plain answer can itself be JSON with a ``role``, so only the records that
    Kimi Code frames its output with identify the format: its version first and
    the session's resume hint last. Kimi Code 0.38.0 omits the version when
    ``KIMI_CODE_LEGACY_FLAG`` is set, so either one is enough.
    """
    lines = [line for line in stdout.splitlines() if line.strip()]
    if not lines:
        return False
    return _is_meta_record(lines[0], "system.version") or _is_meta_record(
        lines[-1], "session.resume_hint"
    )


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
    """Build a list of common install locations for Kimi (npm, installer, uv, cargo, pipx)."""
    paths = _default_cli_fallback_paths("kimi")
    names = _candidate_binary_names("kimi")

    # Add pipx/uv standard paths if not already covered
    extra_dirs: list[str] = []
    if sys.platform == "win32":
        # Common locations for uv/cargo/pip on Windows
        extra_dirs.extend(
            [
                os.path.expandvars(r"%USERPROFILE%\.cargo\bin"),
                os.path.expandvars(r"%USERPROFILE%\.local\bin"),
                os.path.expandvars(r"%APPDATA%\uv\bin"),
            ]
        )
        # Search Python Scripts directories for recent versions
        for v in range(15, 11, -1):  # 3.15 down to 3.12
            extra_dirs.append(
                os.path.expandvars(rf"%USERPROFILE%\AppData\Roaming\Python\Python3{v}\Scripts")
            )
    else:
        # On Unix, ~/.local/bin is already in default_cli_fallback_paths.
        # Cargo might not be.
        extra_dirs.append(os.path.expanduser("~/.cargo/bin"))
    # Kimi Code's own installer targets this directory on every platform.
    extra_dirs.append(os.path.expanduser("~/.kimi-code/bin"))

    for d in extra_dirs:
        for name in names:
            paths.append(str(pathlib.Path(d) / name))

    return paths


class KimiAdapter:
    """Non-interactive Kimi CLI: ``kimi -p`` (Kimi Code) or ``kimi --print`` (kimi-cli).

    Neither is a plain-stdout streamer: Kimi Code answers in JSON records, and
    kimi-cli prints its final message in one piece.
    """

    name = "kimi"
    binary_env_key = "KIMI_BIN"
    install_hint = _INSTALL_HINT
    auth_hint = "Run: kimi login"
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
        cli = _classify_kimi_cli(version_output or "")
        if cli is _KimiCli.RETIRED:
            return CLIProbe(
                installed=False,
                version=version,
                logged_in=None,
                bin_path=None,
                detail=_retired_detail(version),
            )
        if cli is _KimiCli.KIMI_CODE:
            code_logged_in, code_detail = _check_kimi_code_auth()
            return CLIProbe(
                installed=True,
                version=version,
                logged_in=code_logged_in,
                bin_path=binary_path,
                detail=code_detail,
            )

        upgrade_note = ""
        if version and semver_to_tuple(version) < semver_to_tuple(_LEGACY_MIN_VERSION):
            upgrade_note = (
                f" kimi-cli {version} is below tested minimum {_LEGACY_MIN_VERSION} and is "
                f"no longer maintained; install Kimi Code CLI: {_INSTALL_HINT}"
            )

        # First, try 'kimi login status' for native CLI auth probe
        logged_in: bool | None = None
        auth_detail = ""
        try:
            auth_proc = subprocess.run(
                [binary_path, "login", "status"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=_PROBE_TIMEOUT_SEC,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            # login status unavailable; still fall back below (API key / config.toml).
            auth_detail = "Could not verify login status (timeout or OS error)."
        else:
            logged_in, auth_detail = _classify_kimi_login_status(
                auth_proc.returncode, auth_proc.stdout, auth_proc.stderr
            )

        # `kimi login status` misses some API-key-only setups; timeouts return None —
        # both cases should merge env/config.toml auth when applicable.
        if logged_in is not True:
            logged_in_fb, auth_detail_fb = _check_kimi_auth_fallback()
            if logged_in is None or logged_in_fb is True:
                logged_in = logged_in_fb
                auth_detail = auth_detail_fb

        detail = auth_detail + upgrade_note
        return CLIProbe(
            installed=True,
            version=version,
            logged_in=logged_in,
            bin_path=binary_path,
            detail=detail.strip(),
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

        cli = _kimi_cli(binary)
        if cli is _KimiCli.RETIRED:
            raise RuntimeError(_retired_detail(None))

        ws = workspace or os.getcwd()

        argv: list[str]
        stdin: str | None
        env: dict[str, str] | None = None
        if cli is _KimiCli.KIMI_CODE:
            # Prompt mode already runs unattended and rejects --yolo. It reads the
            # prompt only from the option value and works in the process cwd. Its
            # text output decorates the answer, so ask for JSON records.
            argv = [binary, "-p", prompt, "--output-format", "stream-json"]
            stdin = None
            env = _api_key_env_values() or None
        else:
            # Every kimi-cli invocation is forced into a one-shot, non-interactive mode.
            # We use --print and --yolo to ensure no interactive prompts block the agent.
            # Stdin is used via --input-format text to handle large prompts safely.
            argv = [
                binary,
                "--print",
                "--input-format",
                "text",
                "--output-format",
                "text",
                "--final-message-only",
                "--yolo",
                "-w",
                ws,
            ]
            stdin = prompt

        resolved_model = (model or "").strip()
        if resolved_model:
            argv.extend(["-m", resolved_model])

        return CLIInvocation(
            argv=tuple(argv),
            stdin=stdin,
            cwd=ws,
            env=env,
            timeout_sec=self.default_exec_timeout_sec,
        )

    def parse(self, *, stdout: str, stderr: str, returncode: int) -> str:
        # The output shows which CLI ran. The installed binary does not: it can be
        # replaced by the other CLI while a prompt runs.
        if _is_stream_json(stdout):
            stdout = _final_assistant_message(stdout)
        return require_nonempty_output(stdout, stderr, returncode, self.explain_failure)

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
