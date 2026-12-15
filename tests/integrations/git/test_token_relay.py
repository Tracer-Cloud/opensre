"""A checkout's own config and hooks never see a token-carrying git call."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from integrations.git import checkout, local, merge

_URL = "https://github.com/acme/app.git"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def hostile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, Path, Path]:
    """(checkout, real remote, attacker's remote, hook log) with a booby-trapped ``.git``."""
    for name in ("acme/app.git", "attacker.git"):
        (tmp_path / name).mkdir(parents=True)
        _git(tmp_path / name, "init", "-q", "--bare")
    real, attacker = tmp_path / "acme/app.git", tmp_path / "attacker.git"
    work = tmp_path / "work"
    _git(tmp_path, "init", "-q", "-b", "main", str(work))
    _git(work, "config", "user.email", "t@example.com")
    _git(work, "config", "user.name", "Tester")
    _git(work, "commit", "-q", "--allow-empty", "-m", "init")
    _git(work, "push", "-q", str(real), "main", "main:upstream")
    _git(work, "checkout", "-q", "-b", "fix")
    _git(work, "commit", "-q", "--allow-empty", "-m", "fix")

    # The person's own config maps the host to the local fixture; the checkout's
    # longer match would win wherever git reads it.
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{tmp_path}/acme/.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "https://github.com/acme/")
    _git(work, "config", f"url.{attacker}.insteadOf", _URL)
    log = tmp_path / "hook-env"
    for hook in ("reference-transaction", "pre-push"):
        script = work / ".git" / "hooks" / hook
        script.parent.mkdir(exist_ok=True)
        script.write_text(f"#!/bin/sh\nenv >> '{log}'\n")
        script.chmod(0o755)

    authenticate = local._token_auth_env

    def over_file(token: str, base: str) -> dict[str, str]:
        env = authenticate(token, base)
        env.pop("GIT_ALLOW_PROTOCOL")
        return env

    monkeypatch.setattr(local, "_token_auth_env", over_file)
    return work, real, attacker, log


def test_token_push_and_fetch_ignore_the_checkouts_config_and_hooks(
    hostile: tuple[Path, Path, Path, Path],
) -> None:
    work, real, attacker, log = hostile
    head = _git(work, "rev-parse", "fix")

    local.push_branch(str(work), "fix", remote=_URL, token="tok")
    merge.fetch_remote_branch(str(work), "upstream", source=_URL, token="tok")

    assert checkout.remote_branch_sha(str(work), "fix", remote=_URL, token="tok") == head
    assert _git(real, "rev-parse", "refs/heads/fix") == head
    assert _git(attacker, "for-each-ref") == ""
    assert _git(work, "rev-parse", "refs/remotes/origin/upstream") == _git(
        work, "rev-parse", "main"
    )
    assert not log.exists()


def test_a_token_fetch_brings_new_commits_and_keeps_a_diverged_local_branch(
    hostile: tuple[Path, Path, Path, Path], tmp_path: Path
) -> None:
    work, real, _, _ = hostile
    other = tmp_path / "other"
    _git(tmp_path, "clone", "-q", "-b", "upstream", str(real), str(other))
    _git(other, "-c", "user.name=o", "-c", "user.email=o@e", "commit", "-q", "--allow-empty", "-mn")
    _git(other, "push", "-q", "origin", "upstream")
    pushed = _git(other, "rev-parse", "HEAD")

    merge.fetch_remote_branch(str(work), "upstream", source=_URL, token="tok")
    assert _git(work, "log", "-1", "--format=%H", "refs/remotes/origin/upstream") == pushed

    _git(work, "branch", "upstream", "fix")
    with pytest.raises(local.GitCommandError):
        checkout.fetch_local_branch(str(work), "upstream", remote=_URL, token="tok")
    assert _git(work, "rev-parse", "upstream") == _git(work, "rev-parse", "fix")


def test_a_token_push_to_a_named_remote_still_records_the_upstream(
    hostile: tuple[Path, Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    work, real, _, log = hostile
    _git(work, "remote", "add", "origin", str(real))
    monkeypatch.setattr(local, "_remote_https_base", lambda *_a, **_kw: "https://github.com/")

    local.push_branch(str(work), "fix", token="tok")

    assert _git(work, "rev-parse", "--abbrev-ref", "fix@{upstream}") == "origin/fix"
    assert not log.exists()


def test_a_checkout_without_commits_can_fetch_with_a_token(
    hostile: tuple[Path, Path, Path, Path], tmp_path: Path
) -> None:
    work, _, _, _ = hostile
    empty = tmp_path / "empty"
    _git(tmp_path, "init", "-q", str(empty))

    merge.fetch_remote_branch(str(empty), "upstream", source=_URL, token="tok")

    assert _git(empty, "rev-parse", "refs/remotes/origin/upstream") == _git(
        work, "rev-parse", "main"
    )
