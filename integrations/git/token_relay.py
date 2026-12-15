"""A throwaway bare repository that token-carrying git calls run from.

git reads the config and hooks of the repository it runs in, and a checkout's can
be written by anything that ran there (a coding agent, the code under test). A
proxy with TLS checks off, a ``reference-transaction`` hook, or a credential
helper named there would receive OpenSRE's token even when the URL is pinned.
The relay shares the checkout's objects and refs but none of its config or hooks,
so only the person's own git config applies.
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

from infrastructure.safety.git_subprocess import git_subprocess_env
from integrations.git.errors import GIT_UNAVAILABLE, NOT_A_GIT_REPO, GitCommandError

_TIMEOUT_SEC = 60
# Background maintenance would outlive the call and race the directory's removal.
_RELAY_CONFIG = "[gc]\n\tauto = 0\n[maintenance]\n\tauto = false\n"


def _git(directory: str, *args: str) -> str:
    try:
        result = subprocess.run(  # nosemgrep: dangerous-subprocess-use-audit
            ["git", *args],
            cwd=directory,
            capture_output=True,
            text=True,
            timeout=_TIMEOUT_SEC,
            # ``packed-refs`` below is only read by the files ref format.
            env=git_subprocess_env({"GIT_DEFAULT_REF_FORMAT": "files"}),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GitCommandError(GIT_UNAVAILABLE, "git could not prepare the transfer.") from exc
    if result.returncode != 0:
        raise GitCommandError(NOT_A_GIT_REPO, result.stderr.strip() or "Not a git repository.")
    return result.stdout


@contextmanager
def token_relay(workspace: str) -> Iterator[str]:
    """Yield a bare repository with *workspace*'s objects and refs, removed afterwards.

    Objects are shared, not copied. Refs are a snapshot: what a fetch writes here
    reaches *workspace* only when the caller fetches it from the relay, without a token.
    """

    def git_path(name: str) -> Path:
        # Relative to the checkout, and shared between linked worktrees.
        return (
            Path(workspace) / _git(workspace, "rev-parse", "--git-path", name).strip()
        ).resolve()

    object_format = _git(workspace, "rev-parse", "--show-object-format").strip()
    with tempfile.TemporaryDirectory(prefix="opensre-git-relay-") as relay:
        _git(relay, "init", "-q", "--bare", "--template=", f"--object-format={object_format}")
        root = Path(relay)
        with (root / "config").open("a", encoding="utf-8") as config:
            config.write(_RELAY_CONFIG)
        (root / "objects" / "info").mkdir(parents=True, exist_ok=True)
        (root / "objects" / "info" / "alternates").write_text(
            f"{git_path('objects')}\n", encoding="utf-8"
        )
        (root / "packed-refs").write_text(
            _git(workspace, "for-each-ref", "--format=%(objectname) %(refname)"), encoding="utf-8"
        )
        # A refspec may say HEAD, which must mean the checkout's commit here too.
        # A checkout without commits has none, and can still fetch.
        with suppress(GitCommandError):
            head = _git(workspace, "rev-parse", "--verify", "--quiet", "HEAD^{commit}")
            (root / "HEAD").write_text(head, encoding="utf-8")
        shallow = git_path("shallow")
        if shallow.is_file():
            shutil.copyfile(shallow, root / "shallow")
        yield relay


__all__ = ["token_relay"]
