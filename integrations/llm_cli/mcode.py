"""MiniMax Code CLI adapter (``mcode exec``, non-interactive).

MiniMax Code owns its login (``mcode login``) and saved API key
(``mcode provider set-minimax-key``) under its data directory.
"""

from __future__ import annotations

import os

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
    MINIMAX_CODE_CLI_ENV_PREFIXES,
    prefixed_env_values,
)
from integrations.llm_cli.output import require_nonempty_output
from integrations.llm_cli.probe_utils import run_version_probe
from integrations.llm_cli.semver_utils import parse_semver_three_part

_PROBE_TIMEOUT_SEC = 10.0
_INSTALL_HINT = "npm i -g @minimax-ai/code"


def _fallback_mcode_paths() -> list[str]:
    return _default_cli_fallback_paths("mcode")


class MiniMaxCodeAdapter:
    """Non-interactive MiniMax Code CLI (``mcode exec``, prompt on stdin)."""

    name = "mcode"
    streams_plain_stdout = True
    binary_env_key = "MCODE_BIN"
    install_hint = _INSTALL_HINT
    auth_hint = "Run: mcode login, or save an API key with mcode provider set-minimax-key"
    min_version: str | None = None
    default_exec_timeout_sec = DEFAULT_EXEC_TIMEOUT_SEC

    def _resolve_binary(self) -> str | None:
        return resolve_cli_binary(
            explicit_env_key="MCODE_BIN",
            binary_names=_candidate_binary_names("mcode"),
            fallback_paths=_fallback_mcode_paths,
        )

    def detect(self) -> CLIProbe:
        binary = self._resolve_binary()
        if not binary:
            return CLIProbe(
                installed=False,
                version=None,
                logged_in=None,
                bin_path=None,
                detail=f"MiniMax Code CLI not found. Install with `{_INSTALL_HINT}`.",
            )

        version_output, version_error = run_version_probe(
            binary,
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

        # MiniMax Code has no auth-status command, and `mcode provider list`
        # reports the managed login as active even when signed out.
        return CLIProbe(
            installed=True,
            version=parse_semver_three_part(version_output or ""),
            logged_in=None,
            bin_path=binary,
            detail="MiniMax Code CLI installed; the run will verify credentials.",
        )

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
                f"MiniMax Code CLI not found. Install with `{_INSTALL_HINT}` or set MCODE_BIN."
            )

        cwd = workspace or os.getcwd()
        # Stdin keeps large prompts under the OS argv limit. Text output is the
        # final answer only.
        argv = [binary, "exec", "--input", "-"]
        resolved_model = (model or "").strip()
        if resolved_model:
            argv.extend(["--model", resolved_model])

        return CLIInvocation(
            argv=tuple(argv),
            stdin=prompt,
            cwd=cwd,
            env=prefixed_env_values(MINIMAX_CODE_CLI_ENV_PREFIXES) or None,
            timeout_sec=self.default_exec_timeout_sec,
        )

    def parse(self, *, stdout: str, stderr: str, returncode: int) -> str:
        return require_nonempty_output(stdout, stderr, returncode, self.explain_failure)

    def explain_failure(self, *, stdout: str, stderr: str, returncode: int) -> str:
        from integrations.llm_cli.failure_explain import explain_cli_failure

        combined = f"{stderr or ''} {stdout or ''}"
        extra: tuple[str, ...] = ()
        if "Sign in to MiniMax" in combined:
            extra = ("Not logged in. Run: mcode login",)

        return explain_cli_failure(
            exit_label="mcode exec",
            stdout=stdout,
            stderr=stderr,
            returncode=returncode,
            extra_messages=extra,
        )
