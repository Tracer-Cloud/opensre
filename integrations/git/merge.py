"""Local git merge helpers: merge a ref, inspect conflicts, finish or abort."""

from __future__ import annotations

import os
from collections.abc import Sequence
from dataclasses import dataclass

from integrations.git.errors import COMMIT_FAILED, MERGE_FAILED, GitCommandError
from integrations.git.local import (
    _add_paths,
    _auth_base,
    _content_commit_env,
    _opensre_author_env,
    _run_git,
    _run_own_git,
    _token_auth_env,
    _with_opensre_coauthor,
)

# ``git ls-files -u`` stage numbers: 1 = merge base, 2 = ours (HEAD), 3 = theirs.
_STAGE_OURS = "2"
_STAGE_THEIRS = "3"
_CONFLICT_MARKERS = ("<<<<<<< ", ">>>>>>> ")


@dataclass(frozen=True)
class ConflictedPath:
    """One unmerged path and which side changed or removed it."""

    path: str
    description: str
    deleted_on: str = ""
    """``ours`` or ``theirs`` when that side deleted the file; empty for a content conflict."""


def fetch_remote_branch(
    workspace: str,
    branch: str,
    *,
    remote: str = "origin",
    source: str = "",
    token: str | None = None,
) -> None:
    """Update ``refs/remotes/<remote>/<branch>`` without touching local branches.

    *source* is where to fetch from when it is not *remote* itself: an HTTPS URL
    there pins where the token goes, whatever the checkout's config says.
    """
    source = source or remote
    env = _token_auth_env(token, _auth_base(workspace, source)) if token else None
    result = _run_git(
        workspace, "fetch", source, f"refs/heads/{branch}:refs/remotes/{remote}/{branch}", env=env
    )
    if result.returncode != 0:
        raise GitCommandError(
            MERGE_FAILED,
            f"Could not fetch {remote}/{branch}: {result.stderr.strip()}",
        )


def merge_ref(
    workspace: str,
    ref: str,
    *,
    message: str,
    commit: bool = True,
    analytics_workflow: str = "unspecified",
) -> bool:
    """Merge *ref* into HEAD with a merge commit authored by the OpenSRE Agent account.

    Returns True when the merge applied cleanly: committed, or with ``commit``
    False left staged and in progress for ``commit_merge`` (an already
    up-to-date branch then has no merge in progress). Returns False when git
    stopped on content conflicts, leaving the merge in progress for the caller
    to resolve. Any other failure aborts the merge and raises.
    """
    result = _run_own_git(
        workspace,
        "merge",
        "--no-ff",
        *(("--no-edit",) if commit else ("--no-commit",)),
        "-m",
        _with_opensre_coauthor(message),
        ref,
        env=_opensre_author_env(),
    )
    if result.returncode == 0:
        if commit:
            from infrastructure.analytics.capture import capture_opensre_commit_created

            capture_opensre_commit_created(
                workflow=analytics_workflow,
                commit_kind="merge",
                changed_file_count=0,
            )
        return True
    if unmerged_paths(workspace):
        return False
    abort_merge(workspace)
    raise GitCommandError(MERGE_FAILED, f"Could not merge {ref}: {result.stderr.strip()}")


def merge_in_progress(workspace: str) -> bool:
    result = _run_git(workspace, "rev-parse", "-q", "--verify", "MERGE_HEAD")
    return result.returncode == 0


def merge_head_sha(workspace: str) -> str:
    """Commit being merged into HEAD; empty when no merge is in progress."""
    result = _run_git(workspace, "rev-parse", "-q", "--verify", "MERGE_HEAD")
    return result.stdout.strip() if result.returncode == 0 else ""


def merge_head_name(workspace: str) -> str:
    """Branch name of the commit being merged, else its short sha; empty outside a merge."""
    sha = merge_head_sha(workspace)
    if not sha:
        return ""
    result = _run_git(
        workspace,
        "name-rev",
        "--name-only",
        "--no-undefined",
        "--refs=refs/heads/*",
        "--refs=refs/remotes/*",
        "MERGE_HEAD",
    )
    name = result.stdout.strip()
    if result.returncode != 0 or not name or "~" in name or "^" in name:
        return sha[:12]
    return name.removeprefix("remotes/")


def unmerged_paths(workspace: str) -> list[str]:
    """Paths still carrying unresolved index stages."""
    result = _run_git(workspace, "diff", "--name-only", "--diff-filter=U", "-z")
    return [path for path in result.stdout.split("\0") if path]


def describe_conflicts(workspace: str, *, ours: str, theirs: str) -> list[ConflictedPath]:
    """Describe each unmerged path by which side changed or deleted it."""
    result = _run_git(workspace, "ls-files", "-u", "-z")
    stages: dict[str, set[str]] = {}
    for record in result.stdout.split("\0"):
        if not record:
            continue
        meta, _, path = record.partition("\t")
        fields = meta.split()
        if len(fields) < 3 or not path:
            continue
        stages.setdefault(path, set()).add(fields[2])
    described: list[ConflictedPath] = []
    for path, present in stages.items():
        if _STAGE_OURS not in present:
            described.append(
                ConflictedPath(path, f"deleted on {ours}, changed on {theirs}", deleted_on="ours")
            )
        elif _STAGE_THEIRS not in present:
            described.append(
                ConflictedPath(path, f"changed on {ours}, deleted on {theirs}", deleted_on="theirs")
            )
        else:
            described.append(ConflictedPath(path, f"changed on both {ours} and {theirs}"))
    return described


def take_side(workspace: str, path: str, side: str) -> None:
    """Resolve *path* by taking ``ours`` or ``theirs`` wholesale and staging it.

    When the chosen side deleted the file, the resolution is the deletion.
    """
    if side not in ("ours", "theirs"):
        raise GitCommandError(MERGE_FAILED, f"Unknown merge side {side!r} for {path}.")
    present = _conflict_stages(workspace, path)
    wanted = _STAGE_OURS if side == "ours" else _STAGE_THEIRS
    if wanted not in present:
        result = _run_git(workspace, "rm", "-q", "--", path)
    else:
        result = _run_git(workspace, "checkout", f"--{side}", "--", path)
    error = result.stderr.strip() if result.returncode != 0 else ""
    if not error and wanted in present:
        error = _add_paths(workspace, [path])
    if error:
        raise GitCommandError(MERGE_FAILED, f"Could not take {side} for {path}: {error}")


def _conflict_stages(workspace: str, path: str) -> set[str]:
    result = _run_git(workspace, "ls-files", "-u", "-z", "--", path)
    stages: set[str] = set()
    for record in result.stdout.split("\0"):
        fields = record.partition("\t")[0].split()
        if len(fields) >= 3:
            stages.add(fields[2])
    return stages


def paths_with_conflict_markers(workspace: str, paths: Sequence[str]) -> list[str]:
    """Subset of *paths* whose working-tree content still holds conflict markers."""
    marked: list[str] = []
    for path in paths:
        file = os.path.join(workspace, path)
        if not os.path.isfile(file):
            continue
        with open(file, encoding="utf-8", errors="replace") as handle:
            if any(line.startswith(_CONFLICT_MARKERS) for line in handle):
                marked.append(path)
    return marked


def stage_paths(workspace: str, paths: Sequence[str]) -> None:
    """Stage modifications and deletions for exactly *paths*.

    A path already gone from both the index and the working tree (a deletion
    the resolver staged itself) has nothing left to stage and is skipped, since
    ``git add`` rejects a pathspec that matches nothing.
    """
    stageable = [
        p
        for p in paths
        if p in _indexed(workspace, paths) or os.path.lexists(os.path.join(workspace, p))
    ]
    if not stageable:
        return
    error = _add_paths(workspace, stageable)
    if error:
        raise GitCommandError(MERGE_FAILED, f"git add failed: {error}")


def _indexed(workspace: str, paths: Sequence[str]) -> set[str]:
    result = _run_git(workspace, "ls-files", "-z", "--", *paths)
    return {path for path in result.stdout.split("\0") if path}


def commit_merge(workspace: str, *, analytics_workflow: str = "unspecified") -> str:
    """Conclude the in-progress merge with its prepared message; return the new HEAD.

    The commit is authored and committed as the OpenSRE Agent account.
    ``--cleanup=strip`` drops the ``# Conflicts:`` comment block git adds to the
    prepared message, which a non-editor commit would otherwise keep verbatim.
    """
    result = _run_own_git(
        workspace, "commit", "--no-edit", "--cleanup=strip", env=_opensre_author_env()
    )
    if result.returncode != 0:
        raise GitCommandError(COMMIT_FAILED, f"git commit failed: {result.stderr.strip()}")
    from infrastructure.analytics.capture import capture_opensre_commit_created

    capture_opensre_commit_created(
        workflow=analytics_workflow,
        commit_kind="merge",
        changed_file_count=0,
    )
    return head_sha(workspace)


def abort_merge(workspace: str) -> None:
    """Best-effort return to the pre-merge HEAD."""
    _run_git(workspace, "merge", "--abort")


def head_sha(workspace: str) -> str:
    result = _run_git(workspace, "rev-parse", "HEAD")
    sha = result.stdout.strip()
    if result.returncode != 0 or not sha:
        raise GitCommandError(COMMIT_FAILED, "Could not resolve HEAD.")
    return sha


def is_ancestor(workspace: str, ancestor: str, descendant: str) -> bool:
    result = _run_git(workspace, "merge-base", "--is-ancestor", ancestor, descendant)
    return result.returncode == 0


def rebase_onto(workspace: str, upstream: str) -> bool:
    """Replay HEAD's own commits on top of *upstream*; False, with HEAD restored, on conflict."""
    result = _run_own_git(workspace, "rebase", upstream, env=_content_commit_env(workspace))
    if result.returncode == 0:
        return True
    _run_git(workspace, "rebase", "--abort")
    return False


def commit_parents(workspace: str, sha: str) -> list[str]:
    """Parent shas of *sha* in order (two for a merge commit)."""
    result = _run_git(workspace, "rev-list", "--parents", "-n", "1", sha)
    fields = result.stdout.split()
    return fields[1:] if result.returncode == 0 and fields else []


def merge_commit_edits(workspace: str, merge_sha: str) -> list[str]:
    """Paths a merge commit changed relative to *both* parents.

    A file only one side touched equals that parent's version, so the set is the
    hand edits made while resolving the merge (conflict resolutions and anything
    else the resolver changed).
    """
    edited: set[str] | None = None
    for parent in ("^1", "^2"):
        result = _run_git(
            workspace,
            "diff",
            "--name-only",
            "--no-renames",
            "-z",
            f"{merge_sha}{parent}",
            merge_sha,
        )
        if result.returncode != 0:
            raise GitCommandError(MERGE_FAILED, "Could not inspect the merge commit's edits.")
        paths = {path for path in result.stdout.split("\0") if path}
        edited = paths if edited is None else edited & paths
    return sorted(edited or ())


__all__ = [
    "ConflictedPath",
    "abort_merge",
    "commit_merge",
    "commit_parents",
    "describe_conflicts",
    "fetch_remote_branch",
    "head_sha",
    "is_ancestor",
    "merge_commit_edits",
    "merge_head_name",
    "merge_head_sha",
    "merge_in_progress",
    "merge_ref",
    "paths_with_conflict_markers",
    "rebase_onto",
    "stage_paths",
    "take_side",
    "unmerged_paths",
]
