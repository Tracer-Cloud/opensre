"""Thin, safe local-git client (branch / commit / push / status / hashing).

Every call shells out to the ``git`` binary in the target *workspace* with an
explicit argument list (never ``shell=True``) and a bounded timeout, and raises a
neutral :class:`GitCommandError` on failure. The push path is deliberately narrow:
it refuses to create or push a *protected* branch (``main``/``master``/the repo
default) and never uses ``--force``. ``push_base_branch`` is the one exception,
kept separate so a direct push to the base branch is always an explicit call.

Vendor-neutral: callers pass a token for HTTPS auth, but nothing here is
GitHub-specific.
"""

from __future__ import annotations

import base64
import os
import subprocess
from collections.abc import Mapping, Sequence
from urllib.parse import urlsplit

from config.constants.git import (
    GIT_ALLOW_PROTOCOL_ENV,
    OPENSRE_COMMIT_COAUTHOR_EMAIL,
    OPENSRE_COMMIT_COAUTHOR_NAME,
    OPENSRE_COMMIT_COAUTHOR_TRAILER,
)
from config.constants.github import GITHUB_TOKEN_CHECKLIST
from infrastructure.process.turn_capacity import HEAVY_WORK_BUSY_MESSAGE, heavy_work_slot
from infrastructure.safety.git_subprocess import (
    git_subprocess_env,
    git_write_safety_config,
    with_git_config,
)
from integrations.git.errors import (
    BRANCH_FAILED,
    COMMIT_FAILED,
    GIT_UNAVAILABLE,
    HEAVY_WORK_BUSY,
    MERGE_FAILED,
    NOT_A_GIT_REPO,
    PROTECTED_BRANCH,
    PUSH_FAILED,
    PUSH_RULE_REJECTED,
    PUSH_STALE,
    GitCommandError,
)
from integrations.git.token_relay import token_relay

_GIT_TIMEOUT_SEC = 60
_GIT_CLONE_TIMEOUT_SEC = 120
# Networked lookups get a tighter bound so a slow/unreachable remote can't stall
# the whole flow (they always have a safe local fallback).
_REMOTE_TIMEOUT_SEC = 15
# Branch names we refuse to create or push to, on top of the resolved default.
_PROTECTED_BRANCHES = frozenset({"main", "master", "develop", "trunk"})
# Read by credential helpers such as ``gh auth git-credential`` when a push carries
# no token of its own and relies on the machine's git credentials.
_CREDENTIAL_HELPER_ENV = (
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GH_ENTERPRISE_TOKEN",
    "GITHUB_ENTERPRISE_TOKEN",
)


def _with_opensre_coauthor(message: str) -> str:
    """Return *message* with OpenSRE's GitHub co-author trailer exactly once."""
    stripped = message.rstrip()
    trailer = OPENSRE_COMMIT_COAUTHOR_TRAILER
    if any(line.strip().lower() == trailer.lower() for line in stripped.splitlines()):
        return stripped
    if not stripped:
        return trailer
    return f"{stripped}\n\n{trailer}"


def _opensre_author_env(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Environment that makes git record the OpenSRE Agent account as author and committer."""
    identity = {
        "GIT_AUTHOR_NAME": OPENSRE_COMMIT_COAUTHOR_NAME,
        "GIT_AUTHOR_EMAIL": OPENSRE_COMMIT_COAUTHOR_EMAIL,
        "GIT_COMMITTER_NAME": OPENSRE_COMMIT_COAUTHOR_NAME,
        "GIT_COMMITTER_EMAIL": OPENSRE_COMMIT_COAUTHOR_EMAIL,
    }
    return {**(env if env is not None else git_subprocess_env()), **identity}


def _content_commit_env(workspace: str) -> dict[str, str]:
    """The environment for a content commit: the OpenSRE Agent identity where git has none.

    A person's checkout keeps that person as author, with the co-author trailer,
    whether git knows them from its config or from ``GIT_AUTHOR_*`` and
    ``GIT_COMMITTER_*``. A hosted container has neither, and the commit would fail.
    """
    configured = {
        field: _configured_git_value(workspace, f"user.{field}") for field in ("name", "email")
    }
    for role in ("AUTHOR", "COMMITTER"):
        for field in ("name", "email"):
            given = os.environ.get(f"GIT_{role}_{field.upper()}", "").strip()
            if not given and not configured[field]:
                return _opensre_author_env()
    return git_subprocess_env()


def _configured_git_value(workspace: str, key: str) -> str:
    result = _run_git(workspace, "config", "--get", key)
    if result.returncode != 0:
        return ""
    return result.stdout.strip()


def _run_git(
    workspace: str,
    *args: str,
    env: dict[str, str] | None = None,
    timeout: float = _GIT_TIMEOUT_SEC,
) -> subprocess.CompletedProcess[str]:
    """Run ``git <args>`` in *workspace*; raise GitCommandError if git or the directory is missing."""
    if not os.path.isdir(workspace):
        raise GitCommandError(NOT_A_GIT_REPO, f"{workspace} is not a directory.")
    try:
        return subprocess.run(  # nosemgrep: dangerous-subprocess-use-audit
            ["git", *args],
            cwd=workspace,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
        )
    except FileNotFoundError as exc:
        raise GitCommandError(GIT_UNAVAILABLE, "git is not installed or not on PATH.") from exc
    except subprocess.TimeoutExpired as exc:
        raise GitCommandError(
            GIT_UNAVAILABLE, f"git command timed out after {timeout:.0f}s."
        ) from exc


def _run_own_git(
    workspace: str, *args: str, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    """Run a git call that commits or pushes for OpenSRE, safe in a checkout others wrote to.

    No repository hook or fsmonitor program runs, and git gets *env* or else only
    the environment it needs (``git_subprocess_env``).
    """
    base = env if env is not None else git_subprocess_env()
    return _run_git(workspace, *args, env=with_git_config(base, git_write_safety_config()))


def _auth_base(workspace: str, remote: str, *, push: bool = False) -> str:
    """Where a token may be sent for *remote*: the exact HTTPS URL given, else the remote's host.

    A URL pins the destination, so nothing in the checkout's config can redirect
    the credential to another host or repository.
    """
    if _is_url(remote):
        parsed = urlsplit(remote)
        https = parsed.scheme == "https" and parsed.hostname
        return remote if https and not parsed.username and not parsed.password else ""
    return _remote_https_base(workspace, remote, push=push)


def _token_urls(workspace: str, remote: str, *, push: bool = False) -> list[str]:
    """The URLs *remote* stands for: the relay a token call runs from knows no remote names."""
    if _is_url(remote):
        return [remote]
    flags = ("--push", "--all") if push else ()
    result = _run_git(workspace, "remote", "get-url", *flags, remote)
    return result.stdout.split("\n")[:-1] if result.returncode == 0 else []


def list_remote(
    workspace: str,
    remote: str,
    ref: str,
    *,
    token: str | None,
    symref: bool = False,
    timeout: float = _GIT_TIMEOUT_SEC,
) -> subprocess.CompletedProcess[str]:
    """``git ls-remote`` for one *ref*; with *token*, from a relay."""
    options = ("--symref",) if symref else ()
    if not token:
        return _run_git(workspace, "ls-remote", *options, remote, ref, timeout=timeout)
    env = _token_auth_env(token, _auth_base(workspace, remote))
    url = _token_urls(workspace, remote)[0]
    with token_relay(workspace) as relay:
        return _run_git(relay, "ls-remote", *options, url, ref, env=env, timeout=timeout)


def fetch_refspec(
    workspace: str, remote: str, refspec: str, *, token: str | None
) -> subprocess.CompletedProcess[str]:
    """``git fetch`` one ``source:destination`` refspec from *remote* into *workspace*.

    With *token* the network half runs in a relay, and the checkout then takes the
    result from there without the token, under git's usual ref-update checks.
    """
    if not token:
        return _run_git(workspace, "fetch", remote, refspec)
    env = _token_auth_env(token, _auth_base(workspace, remote))
    url = _token_urls(workspace, remote)[0]
    destination = refspec.rpartition(":")[2]
    with token_relay(workspace) as relay:
        fetched = _run_git(relay, "fetch", url, refspec, env=env)
        if fetched.returncode != 0:
            return fetched
        local = git_subprocess_env({GIT_ALLOW_PROTOCOL_ENV: "file"})
        return _run_own_git(workspace, "fetch", relay, f"{destination}:{destination}", env=local)


def _push(
    workspace: str, remote: str, refspec: str, *, token: str | None, track: str = ""
) -> subprocess.CompletedProcess[str]:
    """``git push`` one refspec to *remote*; *track* names the branch to record *remote* for.

    With *token* it runs from a relay, so the checkout's own upstream record is written here.
    """
    if not token:
        tracking = ("--set-upstream",) if track else ()
        env = git_subprocess_env(inherit=_CREDENTIAL_HELPER_ENV)
        return _run_own_git(workspace, "push", *tracking, remote, refspec, env=env)
    env = _token_auth_env(token, _auth_base(workspace, remote, push=True))
    with token_relay(workspace) as relay:
        for url in _token_urls(workspace, remote, push=True):
            result = _run_own_git(relay, "push", url, refspec, env=env)
            if result.returncode != 0:
                return result
    if track:
        head = f"refs/heads/{track}"
        _run_own_git(workspace, "update-ref", f"refs/remotes/{remote}/{track}", head)
        _run_own_git(workspace, "config", f"branch.{track}.remote", remote)
        _run_own_git(workspace, "config", f"branch.{track}.merge", head)
    return result


def _remote_https_base(workspace: str, remote: str = "origin", *, push: bool = False) -> str:
    """Resolve the transport and require one HTTPS host for every push destination."""
    result = _run_git(
        workspace, "remote", "get-url", *(("--push", "--all") if push else ()), remote
    )
    if result.returncode != 0:
        return ""
    bases = {_https_base(url) for url in result.stdout.splitlines()}
    return next(iter(bases)) if len(bases) == 1 else ""


def _https_base(url: str) -> str:
    parsed = urlsplit(url)
    if parsed.scheme == "https" and parsed.hostname and not parsed.username and not parsed.password:
        return f"https://{parsed.hostname}/"
    return ""


def _is_url(destination: str) -> bool:
    return "://" in destination or destination.startswith(("/", "git@", "ssh:"))


def _config(workspace: str, key: str) -> str:
    result = _run_git(workspace, "config", "--get", key)
    return result.stdout.strip() if result.returncode == 0 else ""


def _token_auth_env(token: str, base_url: str) -> dict[str, str]:
    """Env that injects an HTTP Authorization header scoped to *base_url* for this call.

    Uses git's ``GIT_CONFIG_*`` env-config so the token never appears in argv, the
    remote URL, .git/config, or git's output. The header is scoped via
    ``http.<base_url>.extraheader`` so the token is only sent to that host and never
    forwarded to other HTTPS remotes or redirects. This makes the request use the
    *provided* token instead of whatever stale credential the local git credential
    helper might have cached (the usual cause of a 403 on push).
    """
    if not base_url:
        raise GitCommandError(
            "unsupported_auth_transport", "App token authentication requires an HTTPS remote."
        )
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    env = git_subprocess_env({GIT_ALLOW_PROTOCOL_ENV: "https"})
    return with_git_config(env, {f"http.{base_url}.extraheader": f"Authorization: Basic {basic}"})


def is_git_repo(workspace: str) -> bool:
    """True when *workspace* is inside a git work tree."""
    result = _run_git(workspace, "rev-parse", "--is-inside-work-tree")
    return result.returncode == 0 and result.stdout.strip() == "true"


def clone_repository(url: str, workspace: str, *, token: str | None = None) -> None:
    """Clone an HTTPS repository into *workspace* (absent or empty) without prompting.

    Credentials stay confined to the child's environment; without a token the
    clone relies on the repository being public. A full clone is memory-heavy, so
    it waits for a process-wide heavy-work slot and raises ``HEAVY_WORK_BUSY``
    when none frees in time.
    """
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise GitCommandError(NOT_A_GIT_REPO, "Cloning requires an HTTPS repository URL.")
    env = _token_auth_env(token, f"https://{parsed.netloc}/") if token else dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    with heavy_work_slot() as started:
        result = (
            _run_git(
                os.path.dirname(workspace),
                "clone",
                "--",
                url,
                workspace,
                env=env,
                timeout=_GIT_CLONE_TIMEOUT_SEC,
            )
            if started
            else None
        )
    if result is None:
        raise GitCommandError(HEAVY_WORK_BUSY, HEAVY_WORK_BUSY_MESSAGE)
    if result.returncode != 0:
        raise GitCommandError(NOT_A_GIT_REPO, "Could not clone the selected repository.")


def ensure_git_repo(workspace: str) -> None:
    if not is_git_repo(workspace):
        raise GitCommandError(NOT_A_GIT_REPO, f"{workspace} is not a git repository.")


def current_branch(workspace: str) -> str:
    """Name of the currently checked-out branch (empty on detached HEAD)."""
    result = _run_git(workspace, "rev-parse", "--abbrev-ref", "HEAD")
    branch = result.stdout.strip()
    return "" if branch in ("", "HEAD") else branch


def _remote_default_branch(workspace: str, token: str | None, remote: str) -> str:
    """The remote's default branch via ``ls-remote --symref`` (authoritative).

    Bounded by a short timeout and returns "" on any failure/timeout, so a slow or
    unreachable remote never stalls or aborts the caller — they fall back locally.
    """
    try:
        result = list_remote(
            workspace, remote, "HEAD", token=token, symref=True, timeout=_REMOTE_TIMEOUT_SEC
        )
    except GitCommandError:
        return ""
    if result.returncode != 0:
        return ""
    for line in result.stdout.splitlines():
        # "ref: refs/heads/main\tHEAD"
        if line.startswith("ref:"):
            parts = line.split()
            if len(parts) >= 2:
                return parts[1].removeprefix("refs/heads/")
    return ""


def default_branch(workspace: str, *, token: str | None = None, remote: str = "origin") -> str:
    """Resolve the repo's default branch (the usual PR base), or "" if unknown.

    Prefers the local ``origin/HEAD`` pointer; if it isn't configured (common on
    fresh clones), asks the remote directly. Returns "" when neither is available
    (e.g. offline) rather than guessing the current branch — callers must decide
    what to do so a PR never silently targets the wrong base. The remote is asked
    through *remote*: a remote name, or an HTTPS URL that pins where the token goes.
    """
    result = _run_git(workspace, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    if result.returncode == 0 and result.stdout.strip():
        return result.stdout.strip().removeprefix("origin/")
    return _remote_default_branch(workspace, token, remote)


def short_head(workspace: str) -> str:
    """Short SHA of HEAD, or "" if it can't be resolved (e.g. an unborn HEAD)."""
    result = _run_git(workspace, "rev-parse", "--short", "HEAD")
    return result.stdout.strip() if result.returncode == 0 else ""


def changed_paths(workspace: str) -> list[str]:
    """Paths with staged/unstaged/untracked changes (individual files, not dirs).

    Uses ``-z`` (NUL-separated) so paths are returned verbatim: git's default
    porcelain C-quotes filenames with spaces, quotes, or non-ASCII bytes, which
    would then not match on ``git add``/``hash-object``.
    """
    result = _run_git(workspace, "status", "--porcelain", "-z", "--untracked-files=all")
    tokens = result.stdout.split("\0")
    paths: list[str] = []
    i = 0
    while i < len(tokens):
        record = tokens[i]
        i += 1
        if len(record) < 3:
            continue
        # Porcelain: "XY <path>". Rename/copy (R/C) records carry the original path
        # in the next NUL-terminated token.
        path = record[3:]
        if path:
            paths.append(path)
        if record[0] in ("R", "C"):
            orig = tokens[i] if i < len(tokens) else ""
            i += 1
            # A rename deletes the original, so it must be committed too; a copy
            # leaves the original untouched, so it is excluded.
            if record[0] == "R" and orig:
                paths.append(orig)
    return paths


def committed_paths_since(workspace: str, revision: str) -> list[str]:
    """Return committed paths changed since a trusted revision, including rename sources."""
    result = _run_git(
        workspace, "diff", "--name-only", "--no-renames", "-z", revision, "HEAD", "--"
    )
    if result.returncode != 0:
        raise GitCommandError(NOT_A_GIT_REPO, "Could not verify the repair's committed changes.")
    return [path for path in result.stdout.split("\0") if path]


def file_fingerprints(workspace: str, paths: Sequence[str]) -> dict[str, str]:
    """Map each path to a git hash of its current worktree content ("" if unreadable).

    Lets a caller tell whether a file that was already dirty before a run was
    actually *changed* (hash differs) versus left untouched (same hash).
    """
    fingerprints: dict[str, str] = dict.fromkeys(paths, "")
    # Hash all files in a single git invocation (one process, not one per file).
    # Deleted/unreadable paths are filtered out first so they don't fail the batch;
    # they keep the "" fingerprint.
    existing = [p for p in paths if os.path.isfile(os.path.join(workspace, p))]
    if not existing:
        return fingerprints
    result = _run_git(workspace, "hash-object", "--", *existing)
    hashes = result.stdout.splitlines()
    if result.returncode == 0 and len(hashes) == len(existing):
        for path, digest in zip(existing, hashes):
            fingerprints[path] = digest.strip()
    return fingerprints


def staged_paths(workspace: str) -> list[str]:
    """Paths whose index entry differs from HEAD (added, modified, deleted, renamed)."""
    result = _run_git(workspace, "diff", "--cached", "--name-only", "--no-renames", "-z")
    return [path for path in result.stdout.split("\0") if path]


def unstage_paths(workspace: str, paths: Sequence[str]) -> None:
    """Restore the index entries of *paths* from HEAD, leaving the working tree as it is."""
    if not paths:
        return
    result = _run_git(workspace, "reset", "-q", "--", *paths)
    if result.returncode != 0:
        raise GitCommandError(MERGE_FAILED, f"git reset failed: {result.stderr.strip()}")


def changed_since_baseline(workspace: str, *, baseline: Mapping[str, str] | None) -> list[str]:
    """Dirty paths that are new or whose content differs from *baseline* fingerprints."""
    pre_existing = dict(baseline or {})
    current = changed_paths(workspace)
    current_fingerprints = file_fingerprints(workspace, current)
    return [
        path
        for path in current
        if path not in pre_existing or current_fingerprints.get(path, "") != pre_existing[path]
    ]


def is_base_branch(name: str) -> bool:
    """True for the branch names pull requests are normally merged into."""
    return name.strip().casefold() in _PROTECTED_BRANCHES


def assert_not_protected(branch: str, *, protected_extra: str = "") -> None:
    """Raise unless *branch* is a safe, non-base feature branch to push to."""
    name = branch.strip()
    protected = set(_PROTECTED_BRANCHES)
    if protected_extra.strip():
        protected.add(protected_extra.strip())
    if not name or name in protected:
        raise GitCommandError(
            PROTECTED_BRANCH,
            f"Refusing to create or push protected branch '{name or '(empty)'}'. "
            "Work is always shipped on a fresh namespaced branch, never the base branch.",
        )


def create_branch(workspace: str, branch: str, *, base_default: str = "") -> None:
    """Create and switch to *branch* off the current HEAD (protected-name guarded)."""
    assert_not_protected(branch, protected_extra=base_default)
    result = _run_git(workspace, "checkout", "-b", branch)
    if result.returncode != 0:
        raise GitCommandError(
            BRANCH_FAILED, f"Could not create branch '{branch}': {result.stderr.strip()}"
        )


def checkout_branch(workspace: str, branch: str) -> None:
    """Switch to an already-existing local *branch* (does not create one).

    Used to put the workspace on a known branch (typically the resolved base)
    before creating a new branch off it, so the new branch's parent is never
    whatever unrelated branch the workspace happened to have checked out.
    """
    result = _run_git(workspace, "checkout", branch)
    if result.returncode != 0:
        raise GitCommandError(
            BRANCH_FAILED, f"Could not check out branch '{branch}': {result.stderr.strip()}"
        )


def _add_paths(workspace: str, paths: Sequence[str]) -> str:
    """Stage exactly *paths*; return git's error text, or "" when all were staged.

    Tracked paths go through ``git add -u``: plain ``git add <path>`` refuses a
    tracked file inside a directory a ``.gitignore`` rule matches (a package
    under an ``output/`` rule), while ``-u`` stages its change or deletion. New
    files still go through ``git add -A``, so an ignored new file fails here
    instead of being committed.
    """
    listed = _run_own_git(workspace, "ls-files", "-z", "--", *paths)
    indexed = {path for path in listed.stdout.split("\0") if path}
    tracked = [path for path in paths if path in indexed]
    new = [path for path in paths if path not in indexed]
    for flag, group in (("-u", tracked), ("-A", new)):
        if group:
            result = _run_own_git(workspace, "add", flag, "--", *group)
            if result.returncode != 0:
                return result.stderr.strip()
    return ""


def commit_paths(
    workspace: str,
    paths: Sequence[str],
    message: str,
    *,
    analytics_workflow: str = "unspecified",
) -> None:
    """Stage and commit *only* the given paths, excluding any other WIP in the tree.

    ``git add`` registers the paths (so newly created files are tracked), and
    ``git commit --only`` commits exactly those paths — disregarding any other
    staged or unstaged changes the developer may have in the working tree.
    """
    if not paths:
        raise GitCommandError(COMMIT_FAILED, "no files to commit.")

    # Register the paths that still exist (new/modified files) so ``--only`` can
    # commit them; deleted paths (e.g. a rename's original) are skipped here and
    # handled by ``git commit --only``, which records their removal.
    existing = [p for p in paths if os.path.isfile(os.path.join(workspace, p))]
    if existing:
        error = _add_paths(workspace, existing)
        if error:
            raise GitCommandError(COMMIT_FAILED, f"git add failed: {error}")

    commit = _run_own_git(
        workspace,
        "commit",
        "--only",
        "-m",
        _with_opensre_coauthor(message),
        "--",
        *paths,
        env=_content_commit_env(workspace),
    )
    if commit.returncode != 0:
        raise GitCommandError(COMMIT_FAILED, f"git commit failed: {commit.stderr.strip()}")
    from infrastructure.analytics.capture import capture_opensre_commit_created

    capture_opensre_commit_created(
        workflow=analytics_workflow,
        commit_kind="content",
        changed_file_count=len(set(paths)),
    )


def upstream_branch(workspace: str) -> str:
    """``remote/branch`` the current branch tracks, or empty when it tracks nothing."""
    result = _run_git(workspace, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}")
    return result.stdout.strip() if result.returncode == 0 else ""


def push_destination(workspace: str) -> str:
    """Where a push of HEAD lands: ``remote/branch``, or ``owner:branch`` for a fork URL."""
    branch = current_branch(workspace)
    destination, remote_branch = _push_destination(workspace, branch)
    return _push_label(destination, remote_branch)


def push_head_to_upstream(workspace: str, *, token: str | None = None) -> str:
    """Push HEAD where the branch pushes (its push remote, else the branch it tracks).

    A branch without any push or tracking configuration goes to a same-named
    branch on origin. The remote branch must not be a protected base branch.
    Returns the destination as ``push_destination`` labels it.
    """
    branch = current_branch(workspace)
    if not _config(workspace, f"branch.{branch}.remote") and not _push_remote(workspace, branch):
        push_branch(workspace, branch, token=token)
        return f"origin/{branch}"
    destination, remote_branch = _push_destination(workspace, branch)
    assert_not_protected(remote_branch)
    label = _push_label(destination, remote_branch)
    base = (
        _https_base(destination)
        if _is_url(destination)
        else _remote_https_base(workspace, destination, push=True)
    )
    result = _push(workspace, destination, f"HEAD:refs/heads/{remote_branch}", token=token)
    if result.returncode != 0:
        raise GitCommandError(PUSH_FAILED, push_failure_message(label, result.stderr, base))
    return label


_PUSH_DENIED_MARKERS = ("error: 403", "permission to", "denied to")
#: What a refused push means per hosting service, keyed by the remote's host.
_PUSH_DENIED_HINTS = {
    "github.com": (
        "The GitHub credential is not allowed to push to this repository. " + GITHUB_TOKEN_CHECKLIST
    ),
}


def push_failure_message(label: str, stderr: str, https_base: str) -> str:
    """The push error for the user; a refusal by a known host says what the credential lacks.

    ``https_base`` is the remote's ``https://host/`` or "" for other transports;
    only a host with a known hint gets one, so advice never names the wrong service.
    """
    detail = stderr.strip()
    message = f"git push to {label} failed: {detail}"
    host = urlsplit(https_base).hostname or ""
    hint = _PUSH_DENIED_HINTS.get(host.lower())
    if hint is None:
        return message
    lowered = detail.lower()
    if any(marker in lowered for marker in _PUSH_DENIED_MARKERS):
        return f"{message}\n{hint}"
    return message


def _push_destination(workspace: str, branch: str) -> tuple[str, str]:
    """(remote name or URL, branch name there) that ``git push`` would use for *branch*.

    A push remote (as ``gh pr checkout`` sets for a fork) wins over the tracked
    remote; in that triangular setup the remote branch keeps the local name.
    """
    tracked = _config(workspace, f"branch.{branch}.remote") or "origin"
    push_remote = _push_remote(workspace, branch)
    if push_remote and push_remote != tracked:
        return push_remote, branch
    merge_ref = _config(workspace, f"branch.{branch}.merge")
    return tracked, merge_ref.removeprefix("refs/heads/") or branch


def _push_remote(workspace: str, branch: str) -> str:
    return _config(workspace, f"branch.{branch}.pushRemote") or _config(
        workspace, "remote.pushDefault"
    )


def remote_transport_urls(workspace: str) -> tuple[str, ...]:
    """Return the raw origin and effective fetch/push URLs for the current branch."""
    fetch = _run_git(workspace, "remote", "get-url", "origin")
    raw = _config(workspace, "remote.origin.url")
    destination, _branch = _push_destination(workspace, current_branch(workspace))
    if _is_url(destination):
        push = [destination]
    else:
        result = _run_git(workspace, "remote", "get-url", "--push", "--all", destination)
        push = result.stdout.splitlines() if result.returncode == 0 else []
    return tuple(url for url in (raw, fetch.stdout.strip(), *push) if url)


def _push_label(destination: str, remote_branch: str) -> str:
    if not _is_url(destination):
        return f"{destination}/{remote_branch}"
    parts = _repository_path(destination).strip("/").split("/")
    owner = parts[-2] if len(parts) >= 2 else parts[-1]
    return f"{owner}:{remote_branch}"


def _repository_path(url: str) -> str:
    """The path part of a remote URL, including the scp form ``git@host:owner/repo.git``."""
    if "://" in url:
        return urlsplit(url).path
    _host, colon, path = url.partition(":")
    return path if colon and not url.startswith("/") else url


def push_branch(
    workspace: str,
    branch: str,
    *,
    remote: str = "origin",
    base_default: str = "",
    token: str | None = None,
) -> None:
    """Push *branch* to *remote*. Never force, never base branch.

    *remote* is a remote name, whose branch then tracks the pushed one, or an
    HTTPS URL that pins the destination: the token header is scoped to exactly
    that URL and no upstream is recorded. When *token* is given the push
    authenticates with it (an ephemeral HTTP header) instead of the machine's
    cached git credentials; token authentication rejects other transports.
    """
    assert_not_protected(branch, protected_extra=base_default)
    base = _auth_base(workspace, remote, push=True)
    ref = f"refs/heads/{branch}"
    track = "" if _is_url(remote) else branch
    result = _push(workspace, remote, f"{ref}:{ref}", token=token, track=track)
    if result.returncode != 0:
        raise GitCommandError(
            PUSH_FAILED, push_failure_message(_push_label(remote, branch), result.stderr, base)
        )


#: Refusals that come from a branch rule on the remote rather than from the credential.
_PUSH_RULE_MARKERS = (
    "protected branch",
    "gh006",
    "gh013",
    "rule violation",
    "through a pull request",
    "through pull requests",
)
_PUSH_STALE_MARKERS = ("fetch first", "non-fast-forward")


def push_base_branch(
    workspace: str, branch: str, *, remote: str = "origin", token: str | None = None
) -> None:
    """Push the checked-out base *branch* to the same branch on *remote*. Never force.

    The only push allowed to land on a protected branch: reserve it for a user's
    explicit request to skip the pull request. Raises ``PUSH_RULE_REJECTED`` when a
    remote branch rule refuses the push and ``PUSH_STALE`` when the remote branch
    moved past the local one. *remote* may be an HTTPS URL, as for ``push_branch``.
    """
    name = branch.strip()
    if not name or current_branch(workspace) != name:
        raise GitCommandError(
            BRANCH_FAILED, f"Refusing to push '{name or '(empty)'}': it is not checked out."
        )
    base = _auth_base(workspace, remote, push=True)
    ref = f"refs/heads/{name}"
    result = _push(workspace, remote, f"{ref}:{ref}", token=token)
    if result.returncode == 0:
        return
    detail = result.stderr.lower()
    kind = PUSH_FAILED
    if any(marker in detail for marker in _PUSH_RULE_MARKERS):
        kind = PUSH_RULE_REJECTED
    elif any(marker in detail for marker in _PUSH_STALE_MARKERS):
        kind = PUSH_STALE
    raise GitCommandError(
        kind, push_failure_message(_push_label(remote, name), result.stderr, base)
    )
