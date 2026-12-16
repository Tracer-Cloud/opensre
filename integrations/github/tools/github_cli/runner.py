"""Run authenticated ``gh`` subprocesses for the github_cli tools."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

from integrations.github.client import resolve_github_token
from integrations.github.gh_binary import find_gh, gh_missing_message
from integrations.github.tools.github_cli.api_policy import denied_gh_api_call

DEFAULT_TIMEOUT_SECONDS = 60
MAX_TIMEOUT_SECONDS = 120

# ``gh api`` list endpoints answer with the whole object graph: 30 workflow runs
# is ~382k characters against a busy repo. Uncapped, that lands in the message
# and the context budget silently trims the tail, so the agent reads a handful
# of records and cannot tell the rest existed. Cap here instead and say so on
# the payload, matching what ``shell_run`` already does. The cap sits under the
# shared 40,000-byte tool-output budget (``core.tool.output``) so the result's
# envelope is not cut a second time, in the middle; a smaller cap makes the
# model page one file or diff across several calls, each a model round trip.
MAX_GH_OUTPUT_CHARS = 30_000

# Top-level ``gh`` commands that must never run under OpenSRE-injected credentials.
# - auth: ``gh auth token`` prints GH_TOKEN to stdout (self-exfiltration)
# - extension: install/run can download and execute arbitrary code
# - secret: mutate repository secrets
# - codespace / ssh-key / gpg-key / config: credential and host-config mutation surface
# - alias: an alias whose expansion starts with ``!`` is run by a shell
_DENIED_TOP_LEVEL_COMMANDS = frozenset(
    {
        "alias",
        "auth",
        "extension",
        "secret",
        "codespace",
        "ssh-key",
        "gpg-key",
        "config",
    }
)

# Mutating ``gh run`` / ``gh workflow`` subcommands. ``list`` and ``view`` stay
# allowed so a /goal can look up workflow runs by SHA.
#
# The rest read a file from this machine and publish it, or write files from a
# repository of the caller's choosing onto this machine (a clone into gh's own
# extension directory is an installed extension): ``gist create|edit|clone``,
# ``repo clone``, ``release download|upload``.
_DENIED_SUBCOMMANDS: dict[str, frozenset[str]] = {
    "run": frozenset({"rerun", "cancel", "delete", "watch", "download"}),
    "workflow": frozenset({"run", "enable", "disable"}),
    "gist": frozenset({"create", "edit", "clone"}),
    "repo": frozenset({"clone"}),
    "release": frozenset({"download", "upload"}),
    # Actions variables are read by workflows, so setting one changes what CI runs.
    "variable": frozenset({"set", "delete"}),
}
# Three-word commands that grant access or remove a repository.
_DENIED_SUBSUBCOMMANDS = frozenset(
    {("repo", "deploy-key", "add"), ("repo", "deploy-key", "delete")}
)

# Flags whose value is a path on this machine that gh reads and sends to
# GitHub, or a directory gh fills from a repository. The arguments are written
# by the model, so the path could be the credential store or the environment of
# this process; text goes in ``--body`` / ``--notes`` / ``-f key=value`` instead.
_LOCAL_FILE_FLAGS = frozenset(
    {"--body-file", "--env-file", "--input", "--notes-file", "--source", "--clone"}
)
# ``-F`` is ``--body-file`` everywhere except ``gh api``, where it is a typed
# field whose value is read from a file only when it starts with ``@``.
_FIELD_FLAGS = frozenset({"-F", "--field"})
# ``gh release create <tag> <files>...`` uploads every word after the tag.
_RELEASE_CREATE_POSITIONALS = 3

# Top-level ``gh`` commands that do not define ``-R/--repo``: ``gh api`` takes the
# repo in the endpoint path; most ``gh repo``/``gh org``/``gh gist``/``gh project`` and
# friends take it positionally or via ``--owner``. Injecting ``-R`` in front of
# them fails with ``unknown shorthand flag: 'R'`` before gh runs anything.
_REPO_FLAG_FREE_COMMANDS = frozenset(
    {
        "alias",
        "api",
        "completion",
        "gist",
        "help",
        "org",
        "project",
        "repo",
        "status",
        "version",
    }
)

# Global flags that consume a following value (after the ``gh`` binary).
# Note: ``-h`` is ``--help`` (boolean), not a short form of ``--hostname``.
_VALUE_FLAGS = frozenset(
    {
        "-R",
        "--repo",
        "--hostname",
        "--jq",
        "-t",
        "--template",
    }
)


def positional_gh_tokens(args: list[str] | tuple[str, ...]) -> list[str]:
    """Return command positionals with every flag removed, wherever it sits.

    ``gh`` accepts global flags before and after the command word, so
    ``run -R owner/repo rerun 123`` must read as ``run rerun``: a flag between
    the command and its subcommand cannot hide a denied subcommand.
    """
    positionals: list[str] = []
    i = 0
    cleaned = [str(a) for a in args]
    while i < len(cleaned):
        token = cleaned[i]
        if not token:
            i += 1
            continue
        if token == "--":
            positionals.extend(cleaned[i + 1 :])
            break
        if token.startswith("-"):
            name, _, inline = token.partition("=")
            if not inline and name in _VALUE_FLAGS and i + 1 < len(cleaned):
                nxt = cleaned[i + 1]
                if nxt and not nxt.startswith("-"):
                    i += 2
                    continue
            i += 1
            continue
        positionals.append(token)
        i += 1
    return positionals


def denied_gh_command(args: list[str] | tuple[str, ...]) -> str | None:
    """Return the blocked ``gh`` command (or ``command sub``), or None if allowed."""
    positionals = positional_gh_tokens(args)
    if not positionals:
        return None
    command = positionals[0].lower()
    if command in _DENIED_TOP_LEVEL_COMMANDS:
        return command
    sub = positionals[1].lower() if len(positionals) > 1 else ""
    if sub in _DENIED_SUBCOMMANDS.get(command, frozenset()):
        return f"{command} {sub}"
    third = positionals[2].lower() if len(positionals) > 2 else ""
    if (command, sub, third) in _DENIED_SUBSUBCOMMANDS:
        return f"{command} {sub} {third}"
    if (command, sub) == ("repo", "delete"):
        return "repo delete"
    if command == "api":
        blocked = denied_gh_api_call([str(arg) for arg in args])
        if blocked:
            return blocked
    if (command, sub) == ("release", "create") and any(
        # An asset is ``path`` or ``path#label``. A flag's value also lands in
        # the positionals here, so only words that name a real file count.
        Path(word.partition("#")[0]).expanduser().exists()
        for word in positionals[_RELEASE_CREATE_POSITIONALS:]
    ):
        return "release create with files"
    return _local_file_flag(args, command=command)


def _local_file_flag(args: list[str] | tuple[str, ...], *, command: str) -> str | None:
    """The first flag that makes gh read or fill a path on this machine, else None."""
    tokens = [str(arg) for arg in args]
    for index, token in enumerate(tokens):
        if token == "--":
            break
        name, has_inline, inline = token.partition("=")
        if name in _LOCAL_FILE_FLAGS:
            return f"{command} {name}"
        # A short flag may carry its value attached: ``-Fbody.md``.
        attached = token[2:] if token.startswith("-F") and len(token) > 2 else ""
        if name not in _FIELD_FLAGS and not attached:
            continue
        if command != "api":
            return f"{command} -F"
        if has_inline or attached:
            value = attached.removeprefix("=") if attached else inline
        else:
            value = tokens[index + 1] if index + 1 < len(tokens) else ""
        if value.partition("=")[2].startswith("@"):
            return "api -F key=@file"
    return None


def build_gh_argv(*, args: list[str], repo: str | None = None) -> list[str]:
    """Build full argv for ``gh`` including optional ``-R owner/name``.

    The flag is skipped for commands that do not accept it (see
    ``_REPO_FLAG_FREE_COMMANDS``); such commands take the repository positionally.
    """
    argv = ["gh"]
    cleaned_repo = (repo or "").strip()
    positionals = positional_gh_tokens(args)
    command = positionals[0].lower() if positionals else None
    scoped_repo_command = (
        command == "repo"
        and len(positionals) > 1
        and positionals[1]
        in {
            "autolink",
            "deploy-key",
        }
    )
    if cleaned_repo and (command not in _REPO_FLAG_FREE_COMMANDS or scoped_repo_command):
        argv.extend(["-R", cleaned_repo])
    argv.extend(str(a) for a in args)
    return argv


def _redact_secret(text: str, secret: str) -> str:
    if not secret or not text:
        return text
    return text.replace(secret, "***")


def _cap_output(text: str) -> tuple[str, bool]:
    """Return ``text`` within the output cap, and whether anything was dropped."""
    if len(text) <= MAX_GH_OUTPUT_CHARS:
        return text, False
    return text[:MAX_GH_OUTPUT_CHARS], True


def run_gh(
    *,
    args: list[str],
    repo: str | None = None,
    github_token: str | None = None,
    timeout: int | None = None,
) -> dict[str, Any]:
    """Execute ``gh`` with OpenSRE-resolved credentials.

    Never returns the token: denied subcommands that could print or misuse it are
    rejected before spawn, and any accidental token echo in stdout/stderr is
    redacted from the returned payload.
    """
    if not args:
        return {
            "ok": False,
            "error": "args must be a non-empty list of arguments after `gh`.",
            "error_type": "validation_error",
            "argv": ["gh"],
            "exit_code": None,
            "stdout": "",
            "stderr": "",
        }

    blocked = denied_gh_command(args)
    if blocked is not None:
        return {
            "ok": False,
            "error": (
                f"`gh {blocked}` is blocked by OpenSRE (credential / host-config / "
                "extension commands are not allowed via github_cli)."
            ),
            "error_type": "policy_error",
            "argv": build_gh_argv(args=args, repo=repo),
            "exit_code": None,
            "stdout": "",
            "stderr": "",
        }

    token = resolve_github_token(github_token)
    if not token:
        return {
            "ok": False,
            "error": (
                "GitHub token is required. Configure the GitHub integration, or set "
                "an authorized GitHub connection in the OpenSRE app."
            ),
            "error_type": "configuration_error",
            "argv": build_gh_argv(args=args, repo=repo),
            "exit_code": None,
            "stdout": "",
            "stderr": "",
        }

    gh = find_gh()
    if gh is None:
        return {
            "ok": False,
            "error": gh_missing_message(),
            "error_type": "missing_binary",
            "argv": build_gh_argv(args=args, repo=repo),
            "exit_code": None,
            "stdout": "",
            "stderr": "",
        }

    timeout_seconds = DEFAULT_TIMEOUT_SECONDS if timeout is None else int(timeout)
    timeout_seconds = max(1, min(timeout_seconds, MAX_TIMEOUT_SECONDS))
    argv = build_gh_argv(args=args, repo=repo)
    env = os.environ.copy()
    env["GH_TOKEN"] = token
    env["GITHUB_TOKEN"] = token
    # Prefer token auth over ambient gh keyring login.
    env.pop("GH_ENTERPRISE_TOKEN", None)

    try:
        completed = subprocess.run(
            [gh, *argv[1:]],
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            env=env,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            "error": f"gh timed out after {timeout_seconds}s",
            "error_type": "timeout",
            "argv": argv,
            "exit_code": None,
            "stdout": "",
            "stderr": "",
        }
    except OSError as exc:
        return {
            "ok": False,
            "error": f"failed to start gh: {exc}",
            "error_type": "spawn_error",
            "argv": argv,
            "exit_code": None,
            "stdout": "",
            "stderr": "",
        }

    stdout, stdout_truncated = _cap_output(_redact_secret(completed.stdout or "", token))
    stderr, stderr_truncated = _cap_output(_redact_secret(completed.stderr or "", token))
    ok = completed.returncode == 0
    payload: dict[str, Any] = {
        "ok": ok,
        "argv": argv,
        "exit_code": completed.returncode,
        "stdout": stdout,
        "stderr": stderr,
    }
    if stdout_truncated or stderr_truncated:
        payload["truncated"] = True
    if ok and stdout_truncated and stdout.lstrip().startswith(("[", "{")):
        # A cut JSON document is not a partial answer, it is no answer: refuse it
        # outright so the caller narrows the query instead of acting on it.
        payload["ok"] = False
        payload["error"] = (
            f"gh output exceeded {MAX_GH_OUTPUT_CHARS} characters and the JSON was cut, so "
            "this result is incomplete and must not be used. Re-run with --jq to select "
            "only the needed fields, fewer --json fields, or a smaller --limit."
        )
        payload["error_type"] = "output_truncated"
        return payload
    if not ok:
        error_text = stderr.strip() or stdout.strip() or f"gh exited with {completed.returncode}"
        payload["error"] = _redact_secret(error_text, token)
        payload["error_type"] = "gh_error"
    return payload


__all__ = [
    "DEFAULT_TIMEOUT_SECONDS",
    "MAX_GH_OUTPUT_CHARS",
    "MAX_TIMEOUT_SECONDS",
    "build_gh_argv",
    "denied_gh_command",
    "positional_gh_tokens",
    "run_gh",
]
