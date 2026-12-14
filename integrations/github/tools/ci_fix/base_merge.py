"""Bring the PR base branch into a conflicted PR head before fixing its CI."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from integrations.coding_agent import CodingResult, Progress
from integrations.git import (
    ConflictedPath,
    GitCommandError,
    MergeConflicts,
    abort_merge,
    compare_hunks,
    conclude_merge,
    conflict_resolution_task,
    fetch_remote_branch,
    file_fingerprints,
    head_sha,
    is_ancestor,
    merge_committed_by_resolver,
    merge_conflicts,
    merge_head_sha,
    merge_in_progress,
    merge_ref,
    paths_with_conflict_markers,
    render_overview,
    render_review,
    resolution_lines,
    unresolved_conflicts,
)
from integrations.github.git_remote import authenticated_remote
from integrations.github.tools.ci_fix.context import CiFixContext
from integrations.github.tools.ci_fix.errors import (
    ERR_MERGE_CONFLICT,
    ERR_MERGE_DECISION,
    ERR_MERGE_UNSETTLED,
    GitHubCiFixError,
)


@dataclass(frozen=True)
class BaseMergeResult:
    """Outcome of merging the base branch into the PR head."""

    base_branch: str
    commit_sha: str
    resolved_files: tuple[str, ...] = ()
    resolutions: tuple[str, ...] = ()
    """One line per resolved file with the verdict of each conflict."""

    @property
    def summary(self) -> str:
        if not self.resolved_files:
            return f"merged {self.base_branch}"
        detail = "; ".join(self.resolutions) if self.resolutions else ", ".join(self.resolved_files)
        return f"merged {self.base_branch}, resolving conflicts in {detail}"


def base_has_new_commits(workspace: str, ctx: CiFixContext, *, token: str | None = None) -> bool:
    """True when ``origin/<base>`` holds commits the checked-out PR head lacks.

    Decided from git, not GitHub's merge state: a head that is merely behind
    is where a fix to shared files (lockfiles, manifests) creates the conflict
    GitHub only reports after the push.
    """
    try:
        fetch_remote_branch(
            workspace,
            ctx.base_branch,
            source=authenticated_remote(ctx.owner, ctx.repo, token),
            token=token,
        )
        return not is_ancestor(workspace, f"origin/{ctx.base_branch}", "HEAD")
    except GitCommandError as exc:
        raise GitHubCiFixError(exc.kind, exc.message, branch_name=ctx.head_branch) from exc


def merge_base_into_head(
    workspace: str,
    ctx: CiFixContext,
    *,
    baseline: Mapping[str, str],
    resolve_conflicts: Callable[..., CodingResult],
    token: str | None = None,
    console: Any = None,
    on_progress: Progress | None = None,
) -> BaseMergeResult:
    """Merge ``origin/<base>`` into the checked-out PR head, resolving conflicts via the coding agent.

    A clean merge commits directly. Conflicts are handed to *resolve_conflicts*
    with the exact files (and *on_progress* for its steps); the merge is
    committed only when no conflict marker or unmerged path remains, and
    aborted otherwise so the branch is untouched. With a *console*, the
    conflicts are shown before resolving and the verdict per conflict after.
    """
    base_ref = f"origin/{ctx.base_branch}"
    try:
        fetch_remote_branch(
            workspace,
            ctx.base_branch,
            source=authenticated_remote(ctx.owner, ctx.repo, token),
            token=token,
        )
        if merge_ref(
            workspace,
            base_ref,
            message=_merge_message(ctx),
            analytics_workflow="github_ci_fix",
        ):
            return BaseMergeResult(base_branch=ctx.base_branch, commit_sha=head_sha(workspace))
        conflicts = merge_conflicts(workspace, ours=ctx.head_branch, theirs=ctx.base_branch)
        merging = merge_head_sha(workspace)
    except GitCommandError as exc:
        raise GitHubCiFixError(exc.kind, exc.message, branch_name=ctx.head_branch) from exc

    if console is not None:
        render_overview(
            console,
            compare_hunks(workspace, conflicts),
            ours=ctx.head_branch,
            theirs=ctx.base_branch,
        )
    result = resolve_conflicts(_resolution_task(ctx, conflicts), on_progress=on_progress)
    try:
        if not merge_in_progress(workspace):
            return _merge_finished_by_agent(workspace, ctx, merging, conflicts)
        blocked = unresolved_conflicts(workspace, conflicts)
        if not result.success or blocked:
            kind = ERR_MERGE_CONFLICT
            if result.success:
                decided = _left_for_a_person(workspace, conflicts, blocked)
                kind = ERR_MERGE_DECISION if decided else ERR_MERGE_UNSETTLED
            abort_merge(workspace)
            raise _blocked_error(
                ctx, blocked or list(conflicts.paths), result, kind=kind, base_sha=merging
            )
        if console is not None:
            render_review(
                console,
                compare_hunks(workspace, conflicts),
                ours=ctx.head_branch,
                theirs=ctx.base_branch,
            )
        sha = conclude_merge(
            workspace,
            conflicts,
            baseline=baseline,
            analytics_workflow="github_ci_fix",
        )
    except GitCommandError as exc:
        abort_merge(workspace)
        raise GitHubCiFixError(exc.kind, exc.message, branch_name=ctx.head_branch) from exc
    return BaseMergeResult(
        base_branch=ctx.base_branch,
        commit_sha=sha,
        resolved_files=conflicts.names,
        resolutions=resolution_lines(workspace, sha, conflicts),
    )


def _merge_finished_by_agent(
    workspace: str,
    ctx: CiFixContext,
    merging: str,
    conflicts: MergeConflicts,
) -> BaseMergeResult:
    """Accept a merge the coding agent committed itself on the PR branch; refuse one it abandoned."""
    if merge_committed_by_resolver(workspace, conflicts, merging):
        from infrastructure.analytics.capture import capture_opensre_commit_created

        capture_opensre_commit_created(
            workflow="github_ci_fix",
            commit_kind="merge",
            changed_file_count=len(conflicts.names),
        )
        return BaseMergeResult(
            base_branch=ctx.base_branch,
            commit_sha=head_sha(workspace),
            resolved_files=conflicts.names,
        )
    raise GitHubCiFixError(
        ERR_MERGE_CONFLICT,
        (
            f"The coding agent abandoned the merge of {ctx.base_branch} into "
            f"{ctx.head_branch}; conflicts remain in {', '.join(conflicts.names)}. "
            "No push was made."
        ),
        branch_name=ctx.head_branch,
    )


def _left_for_a_person(
    workspace: str, conflicts: MergeConflicts, blocked: list[ConflictedPath]
) -> bool:
    """True when the agent edited a blocked file yet kept conflict markers in it.

    That is how its task tells it to flag a choice for a person. A file it never
    touched still holds git's own markers, which prove nothing on their own; the
    runner retries such a merge and asks a person only when it stays unsettled.
    """
    marked = paths_with_conflict_markers(workspace, [conflict.path for conflict in blocked])
    current = file_fingerprints(workspace, marked)
    return any(current.get(path, "") != conflicts.content.get(path, "") for path in marked)


def _blocked_error(
    ctx: CiFixContext,
    blocked: list[ConflictedPath],
    result: CodingResult,
    *,
    kind: str = ERR_MERGE_CONFLICT,
    base_sha: str = "",
) -> GitHubCiFixError:
    decisions = "; ".join(f"{c.path} ({c.description})" for c in blocked)
    note = " ".join((result.error or result.summary or "").split()).rstrip(".")
    detail = f" Coding agent: {note}." if note else ""
    return GitHubCiFixError(
        kind,
        (
            f"Merging {ctx.base_branch} into {ctx.head_branch} is blocked on "
            f"{len(blocked)} file(s) a person must decide: {decisions}.{detail} "
            "The merge was aborted and no push was made."
        ),
        branch_name=ctx.head_branch,
        base_sha=base_sha,
    )


def _resolution_task(ctx: CiFixContext, conflicts: MergeConflicts) -> str:
    return conflict_resolution_task(
        conflicts,
        merged_ref=f"origin/{ctx.base_branch}",
        context_lines=(
            f"This is {ctx.owner}/{ctx.repo} PR #{ctx.number}: {ctx.title}",
            f"PR: {ctx.url}",
        ),
    )


def _merge_message(ctx: CiFixContext) -> str:
    return (
        f"Merge {ctx.base_branch} into {ctx.head_branch} for the CI fix\n\n"
        f"Generated by OpenSRE from {ctx.url}."
    )


__all__ = ["BaseMergeResult", "base_has_new_commits", "merge_base_into_head"]
