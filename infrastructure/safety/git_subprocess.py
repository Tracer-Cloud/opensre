"""Git child processes that run no program a repository configures and inherit no secrets.

A checkout's ``.git/config`` and ``.git/hooks`` can be written by anyone who ran
code in it (a coding agent, a test suite, a cloned repository). git then runs
what they name: ``core.fsmonitor`` on ``status``/``add``, hooks on ``commit``
and ``push``. The options here switch those off for the call, and the
environment keeps only what git itself needs, so a program git still runs
(a clean filter, a credential helper) never sees OpenSRE's own credentials.
"""

from __future__ import annotations

import os
import tempfile
from collections.abc import Collection, Mapping
from functools import cache
from types import MappingProxyType

from config.constants.git import GIT_OPTIONAL_LOCKS_ENV, GIT_TERMINAL_PROMPT_ENV

_ENV_KEYS = frozenset(
    {
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "TMPDIR",
        "TMP",
        "TEMP",
        "TZ",
        "LANG",
        "LANGUAGE",
        # Commit signing and SSH transports reach their agents through these.
        "SSH_AUTH_SOCK",
        "GNUPGHOME",
        "XDG_CONFIG_HOME",
        "XDG_RUNTIME_DIR",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "no_proxy",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "CURL_CA_BUNDLE",
        # Windows: git for Windows needs these to find itself, its config, and temp.
        "USERPROFILE",
        "HOMEDRIVE",
        "HOMEPATH",
        "APPDATA",
        "LOCALAPPDATA",
        "PROGRAMDATA",
        "SYSTEMROOT",
        "WINDIR",
        "COMSPEC",
        "PATHEXT",
    }
)
# ``GIT_*`` is git's own configuration (identity, ``GIT_SSH_COMMAND``,
# ``GIT_CONFIG_GLOBAL``, ``GIT_CONFIG_*`` entries) that the person set for git.
_ENV_PREFIXES = ("LC_", "GIT_")


def git_subprocess_env(
    extra: Mapping[str, str] | None = None, *, inherit: Collection[str] = ()
) -> dict[str, str]:
    """The process environment reduced to what git needs, plus *inherit* names, then *extra*."""
    env = {
        key: value
        for key, value in os.environ.items()
        if key in _ENV_KEYS or key in inherit or key.startswith(_ENV_PREFIXES)
    }
    if extra:
        env.update(extra)
    return env


def with_git_config(env: Mapping[str, str], config: Mapping[str, str]) -> dict[str, str]:
    """*env* plus *config* as git's ``GIT_CONFIG_KEY_n``/``GIT_CONFIG_VALUE_n`` entries.

    Entries go after any the environment already holds, so a caller's own
    ``GIT_CONFIG_*`` stay intact. They outrank every config file, like ``-c``,
    and keep secrets out of argv.
    """
    merged = dict(env)
    try:
        count = int(merged.get("GIT_CONFIG_COUNT", "0") or "0")
    except ValueError:
        count = 0
    for key, value in config.items():
        merged[f"GIT_CONFIG_KEY_{count}"] = key
        merged[f"GIT_CONFIG_VALUE_{count}"] = value
        count += 1
    merged["GIT_CONFIG_COUNT"] = str(count)
    return merged


@cache
def _empty_hooks_dir() -> str:
    """A private empty directory: as ``core.hooksPath`` it holds no hook on any platform."""
    return tempfile.mkdtemp(prefix="opensre-no-git-hooks-")


def git_write_safety_config() -> dict[str, str]:
    """Config for a git call that commits or pushes for OpenSRE: no hooks, no fsmonitor."""
    return {"core.hooksPath": _empty_hooks_dir(), "core.fsmonitor": "false"}


# Read-only inspection of an untrusted checkout: no fsmonitor program, no
# transport, no ``gpg.program`` for signatures. Hooks need no override because no
# read-only command runs one, and an override would replace the repository's own
# ``core.hooksPath`` in ``git config --get`` answers.
_READ_SAFETY_CONFIG: Mapping[str, str] = MappingProxyType(
    {
        "core.fsmonitor": "false",
        "protocol.allow": "never",
        "log.showSignature": "false",
    }
)


def git_read_env() -> dict[str, str]:
    """Environment for read-only git calls in a checkout anyone may have written to.

    git never prompts, never takes the optional index lock (so ``git status``
    leaves ``.git/index`` untouched), and runs no program the repository's
    config names for these reads.
    """
    env = git_subprocess_env({GIT_TERMINAL_PROMPT_ENV: "0", GIT_OPTIONAL_LOCKS_ENV: "0"})
    return with_git_config(env, _READ_SAFETY_CONFIG)


__all__ = [
    "git_read_env",
    "git_subprocess_env",
    "git_write_safety_config",
    "with_git_config",
]
