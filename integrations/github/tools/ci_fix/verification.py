"""Wait for the checks triggered by a pushed CI fix."""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from integrations.github.tools.ci_fix.context import MERGE_STATE_DIRTY, CiFixContext
from integrations.github.tools.ci_fix.gh import run_gh_json

DEFAULT_CHECK_WAIT_SECONDS = 900
DEFAULT_REGISTRATION_SECONDS = 60
DEFAULT_POLL_INTERVAL_SECONDS = 10
DEFAULT_SETTLE_SECONDS = 30
DEFAULT_HEAD_PROPAGATION_SECONDS = 30

_PR_CHECK_FIELDS = "headRefOid,mergeStateStatus,statusCheckRollup"
_WORKFLOW_RUN_FIELDS = "databaseId,status,conclusion,workflowName"
_COMMIT_RUN_FIELDS = "databaseId,name,workflowName,event,status,conclusion"
_WORKFLOW_RUNS_KEY = "runs"
#: Events that start a workflow on a commit without the push itself: follow-ups
#: of another run (release, auto-merge), the cron and manual dispatches. Their
#: runs say nothing about whether the pushed fix works, and a release build can
#: outlast CI by many minutes.
_NOT_FROM_PUSH_EVENTS = frozenset(
    {"repository_dispatch", "schedule", "workflow_dispatch", "workflow_run"}
)
#: An Actions check's details link names the workflow run it belongs to.
_RUN_ID_IN_DETAILS_URL = re.compile(r"/actions/runs/(\d+)")
_WORKFLOW_RUN_COMPLETED = "completed"
_FAILED_CONCLUSIONS = frozenset(
    {
        "ACTION_REQUIRED",
        "CANCELLED",
        "FAILURE",
        "STALE",
        "STARTUP_FAILURE",
        "TIMED_OUT",
    }
)
_FAILED_STATES = frozenset({"ERROR", "FAILURE", "FAILED"})
_PASSED_CONCLUSIONS = frozenset({"NEUTRAL", "SUCCESS"})
_PASSED_STATES = frozenset({"SUCCESS"})
_SKIPPED_CONCLUSION = "SKIPPED"


class CheckState(StrEnum):
    """Terminal outcome of the checks triggered by the fix push."""

    PASSED = "passed"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    SUPERSEDED = "superseded"
    CONFLICTED = "conflicted"
    CANCELLED = "cancelled"
    """The turn was stopped before the checks concluded; the fix stays pushed."""


@dataclass(frozen=True)
class CheckVerification:
    """Observed post-push PR check outcome."""

    state: CheckState
    check_names: tuple[str, ...]
    failing_checks: tuple[str, ...] = ()
    observed_head_sha: str = ""


def wait_for_pr_checks(
    ctx: CiFixContext,
    *,
    github_token: str | None,
    expected_head_sha: str,
    timeout_seconds: int = DEFAULT_CHECK_WAIT_SECONDS,
    poll_interval_seconds: int = DEFAULT_POLL_INTERVAL_SECONDS,
    settle_seconds: int = DEFAULT_SETTLE_SECONDS,
    registration_seconds: int = DEFAULT_REGISTRATION_SECONDS,
    head_propagation_seconds: int = DEFAULT_HEAD_PROPAGATION_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    is_cancelled: Callable[[], bool] | None = None,
) -> CheckVerification:
    """Poll until the fix commit's PR checks pass, fail, or time out.

    A pushed head GitHub reports as conflicted with its base gets no checks at
    all, so that returns CONFLICTED at once instead of waiting for the timeout.
    ``is_cancelled`` is the turn's stop flag, read before every poll.
    """
    repo = f"{ctx.owner}/{ctx.repo}"
    started_at = monotonic()
    deadline = started_at + max(0, timeout_seconds)
    expected_skips = set(ctx.skipped_check_names)
    targeted_checks = frozenset(check.name for check in ctx.failing_checks)
    actions_run_required = any(check.run_id or check.workflow_name for check in ctx.failing_checks)
    required_external_checks = {
        check.name for check in ctx.failing_checks if not check.run_id and not check.workflow_name
    }
    last_names: tuple[str, ...] = ()
    terminal_signature: tuple[str, ...] = ()
    terminal_since: float | None = None
    expected_head_seen_at: float | None = None

    while True:
        if _stopped(is_cancelled):
            return CheckVerification(state=CheckState.CANCELLED, check_names=last_names)
        payload = run_gh_json(
            ["pr", "view", str(ctx.number), "--json", _PR_CHECK_FIELDS],
            repo=repo,
            github_token=github_token,
        )
        head_sha = str(payload.get("headRefOid") or "").strip()
        checks = _check_rows(payload.get("statusCheckRollup"))
        last_names = tuple(_check_name(check) for check in checks)
        now = monotonic()

        if head_sha == expected_head_sha:
            if expected_head_seen_at is None:
                expected_head_seen_at = now
            if str(payload.get("mergeStateStatus") or "").strip().upper() == MERGE_STATE_DIRTY:
                return CheckVerification(state=CheckState.CONFLICTED, check_names=last_names)
        elif head_sha and (
            head_sha != ctx.head_sha
            or expected_head_seen_at is not None
            or now - started_at >= max(0, head_propagation_seconds)
        ):
            return CheckVerification(
                state=CheckState.SUPERSEDED,
                check_names=last_names,
                observed_head_sha=head_sha,
            )

        # Give the exact commit's checks time to register, then settle only
        # completed workflows. Workflow identities join the signature below so
        # another run appearing during settlement resets the clock.
        if head_sha == expected_head_sha:
            workflows_complete, workflow_signature = _workflow_runs_state(
                repo=repo,
                github_token=github_token,
                expected_head_sha=expected_head_sha,
                require_run=actions_run_required,
            )
        else:
            workflows_complete, workflow_signature = False, ()
        external_checks_registered = required_external_checks.issubset(set(last_names))
        registration_complete = expected_head_seen_at is not None and (
            now - expected_head_seen_at >= max(0, registration_seconds)
        )
        if (
            head_sha == expected_head_sha
            and checks
            and workflows_complete
            and external_checks_registered
            and registration_complete
        ):
            pending = [check for check in checks if not _check_is_terminal(check)]
            if not pending:
                signature = _verification_signature(checks, workflow_signature)
                if signature != terminal_signature:
                    terminal_signature = signature
                    terminal_since = now
                if terminal_since is not None and now - terminal_since >= max(0, settle_seconds):
                    # A skip the repair cannot explain is judged by its workflow run's
                    # verdict; that lookup happens once, at decision time.
                    failed_run_ids: frozenset[str] = frozenset()
                    if _unexplained_skips(
                        checks, expected_skips=expected_skips, targeted_checks=targeted_checks
                    ):
                        failed_run_ids = _failed_run_ids(
                            repo=repo,
                            github_token=github_token,
                            expected_head_sha=expected_head_sha,
                        )
                    failing = tuple(
                        _check_name(check)
                        for check in checks
                        if check_failed(
                            check,
                            expected_skips=expected_skips,
                            targeted_checks=targeted_checks,
                            failed_run_ids=failed_run_ids,
                        )
                    )
                    return CheckVerification(
                        state=CheckState.FAILED if failing else CheckState.PASSED,
                        check_names=last_names,
                        failing_checks=failing,
                    )
            else:
                terminal_signature = ()
                terminal_since = None
        else:
            terminal_signature = ()
            terminal_since = None

        if now >= deadline:
            return CheckVerification(state=CheckState.TIMED_OUT, check_names=last_names)
        sleep(max(0, poll_interval_seconds))


def wait_for_branch_checks(
    ctx: CiFixContext,
    *,
    github_token: str | None,
    expected_head_sha: str,
    timeout_seconds: int = DEFAULT_CHECK_WAIT_SECONDS,
    poll_interval_seconds: int = DEFAULT_POLL_INTERVAL_SECONDS,
    settle_seconds: int = DEFAULT_SETTLE_SECONDS,
    registration_seconds: int = DEFAULT_REGISTRATION_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    is_cancelled: Callable[[], bool] | None = None,
) -> CheckVerification:
    """Poll the workflow runs on the pushed branch commit until they pass, fail, or time out.

    Branch pushes have no PR rollup, so the pushed commit's own workflow runs
    are the verification signal; runs on a later commit never invalidate them,
    so there is no SUPERSEDED outcome here. Only runs the push started count,
    plus any run of a workflow the repair targeted: a release or auto-merge
    run that follows CI is not verification. ``is_cancelled`` is the turn's
    stop flag, read before every poll.
    """
    repo = f"{ctx.owner}/{ctx.repo}"
    started_at = monotonic()
    deadline = started_at + max(0, timeout_seconds)
    targeted_workflows = frozenset(
        check.workflow_name for check in ctx.failing_checks if check.workflow_name
    )
    first_seen_at: float | None = None
    terminal_signature: tuple[str, ...] = ()
    terminal_since: float | None = None
    last_names: tuple[str, ...] = ()

    while True:
        if _stopped(is_cancelled):
            return CheckVerification(state=CheckState.CANCELLED, check_names=last_names)
        commit_runs = _commit_runs(
            repo=repo, github_token=github_token, commit_sha=expected_head_sha
        )
        runs: list[dict[str, Any]] = []
        ignored_run_ids: set[str] = set()
        for run in commit_runs:
            if _verifies_push(run, targeted_workflows):
                runs.append(run)
            elif run.get("databaseId"):
                ignored_run_ids.add(str(run["databaseId"]))
        last_names = tuple(_run_name(run) for run in runs)
        now = monotonic()

        if runs and first_seen_at is None:
            first_seen_at = now
        # Give late workflows time to register after the first run appears.
        registration_complete = first_seen_at is not None and (
            now - first_seen_at >= max(0, registration_seconds)
        )
        all_completed = bool(runs) and all(
            str(run.get("status") or "").strip().lower() == _WORKFLOW_RUN_COMPLETED for run in runs
        )
        if registration_complete and all_completed:
            signature = tuple(
                sorted(
                    f"{run.get('databaseId') or 'unknown'}:"
                    f"{str(run.get('conclusion') or '').strip().lower()}"
                    for run in runs
                )
            )
            if signature != terminal_signature:
                terminal_signature = signature
                terminal_since = now
            if terminal_since is not None and now - terminal_since >= max(0, settle_seconds):
                # Workflow runs alone miss non-Actions check runs and commit
                # statuses (external apps); gate the verdict on those too.
                external_terminal, external_failing = _commit_check_state(
                    repo=repo,
                    github_token=github_token,
                    commit_sha=expected_head_sha,
                    ignored_run_ids=ignored_run_ids,
                )
                if external_terminal:
                    run_failing = (_run_name(run) for run in runs if _run_failed(run))
                    failing = tuple(dict.fromkeys((*run_failing, *external_failing)))
                    return CheckVerification(
                        state=CheckState.FAILED if failing else CheckState.PASSED,
                        check_names=last_names,
                        failing_checks=failing,
                    )
                terminal_signature = ()
                terminal_since = None
        else:
            terminal_signature = ()
            terminal_since = None

        if now >= deadline:
            return CheckVerification(state=CheckState.TIMED_OUT, check_names=last_names)
        sleep(max(0, poll_interval_seconds))


def _commit_runs(
    *,
    repo: str,
    github_token: str | None,
    commit_sha: str,
) -> list[dict[str, Any]]:
    payload = run_gh_json(
        [
            "run",
            "list",
            "--commit",
            commit_sha,
            "--limit",
            "100",
            "--json",
            _COMMIT_RUN_FIELDS,
            "--jq",
            f'{{"{_WORKFLOW_RUNS_KEY}": .}}',
        ],
        repo=repo,
        github_token=github_token,
    )
    return _check_rows(payload.get(_WORKFLOW_RUNS_KEY))


def _verifies_push(run: dict[str, Any], targeted_workflows: frozenset[str]) -> bool:
    """Whether a workflow run on the pushed commit judges the fix.

    A run the push did not start counts only when its workflow is one the
    repair set out to fix. A run without an ``event`` field counts.
    """
    event = str(run.get("event") or "").strip().lower()
    if event not in _NOT_FROM_PUSH_EVENTS:
        return True
    workflow = str(run.get("workflowName") or run.get("name") or "")
    return workflow in targeted_workflows


def _stopped(is_cancelled: Callable[[], bool] | None) -> bool:
    return is_cancelled is not None and bool(is_cancelled())


_STATUS_FAILED_STATES = frozenset({"ERROR", "FAILURE"})
_STATUS_PENDING = "PENDING"
_CHECK_RUN_COMPLETED = "completed"


def _commit_check_state(
    *,
    repo: str,
    github_token: str | None,
    commit_sha: str,
    ignored_run_ids: Iterable[str] = (),
) -> tuple[bool, tuple[str, ...]]:
    """Terminal-ness and failing names across the commit's check runs and statuses.

    Check runs cover both Actions jobs and external check apps; commit statuses
    cover legacy status integrations. Both listings paginate so large CI
    matrices are fully inspected. A pending individual status defers the
    verdict, but the combined ``state`` field is deliberately ignored — GitHub
    reports it as pending for commits with no statuses at all, which would
    stall verification forever. Jobs of ``ignored_run_ids`` (workflow runs that
    do not verify the push) are left out. Returns ``(all_terminal, failing_names)``.
    """
    checks_payload = run_gh_json(
        [
            "api",
            f"repos/{repo}/commits/{commit_sha}/check-runs?per_page=100",
            "--paginate",
            "--slurp",
            "--jq",
            '{"check_runs": (map(.check_runs) | add)}',
        ],
        repo=repo,
        github_token=github_token,
        repo_flag=False,
    )
    ignored = frozenset(ignored_run_ids)
    check_runs = [
        run
        for run in _check_rows(checks_payload.get("check_runs"))
        if _run_id_of(run) not in ignored
    ]
    status_payload = run_gh_json(
        [
            "api",
            f"repos/{repo}/commits/{commit_sha}/status?per_page=100",
            "--paginate",
            "--slurp",
            "--jq",
            '{"statuses": (map(.statuses) | add)}',
        ],
        repo=repo,
        github_token=github_token,
        repo_flag=False,
    )
    statuses = _check_rows(status_payload.get("statuses"))
    all_terminal = all(
        str(run.get("status") or "").strip().lower() == _CHECK_RUN_COMPLETED for run in check_runs
    ) and all(
        str(status.get("state") or "").strip().upper() != _STATUS_PENDING for status in statuses
    )
    failing = [
        _run_name(run)
        for run in check_runs
        if str(run.get("conclusion") or "").strip().upper() in _FAILED_CONCLUSIONS
    ]
    failing.extend(
        str(status.get("context") or "unnamed status")
        for status in statuses
        if str(status.get("state") or "").strip().upper() in _STATUS_FAILED_STATES
    )
    return all_terminal, tuple(dict.fromkeys(failing))


def _run_name(run: dict[str, Any]) -> str:
    return str(run.get("name") or "unnamed run")


def _run_failed(run: dict[str, Any]) -> bool:
    return str(run.get("conclusion") or "").strip().upper() in _FAILED_CONCLUSIONS


def _check_rows(value: Any) -> list[dict[str, Any]]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _check_name(check: dict[str, Any]) -> str:
    return str(check.get("name") or check.get("context") or "unnamed check")


def _workflow_runs_state(
    *,
    repo: str,
    github_token: str | None,
    expected_head_sha: str,
    require_run: bool,
) -> tuple[bool, tuple[str, ...]]:
    payload = run_gh_json(
        [
            "run",
            "list",
            "--commit",
            expected_head_sha,
            "--limit",
            "100",
            "--json",
            _WORKFLOW_RUN_FIELDS,
            "--jq",
            f'{{"{_WORKFLOW_RUNS_KEY}": .}}',
        ],
        repo=repo,
        github_token=github_token,
    )
    runs = _check_rows(payload.get(_WORKFLOW_RUNS_KEY))
    complete = (bool(runs) or not require_run) and all(
        str(run.get("status") or "").strip().lower() == _WORKFLOW_RUN_COMPLETED for run in runs
    )
    signature = tuple(
        sorted(
            f"{run.get('databaseId') or 'unknown'}:{str(run.get('status') or '').strip().lower()}"
            for run in runs
        )
    )
    return complete, signature


def _failed_run_ids(
    *, repo: str, github_token: str | None, expected_head_sha: str
) -> frozenset[str]:
    """Ids of the commit's workflow runs that concluded as failures."""
    payload = run_gh_json(
        [
            "run",
            "list",
            "--commit",
            expected_head_sha,
            "--limit",
            "100",
            "--json",
            _WORKFLOW_RUN_FIELDS,
            "--jq",
            f'{{"{_WORKFLOW_RUNS_KEY}": .}}',
        ],
        repo=repo,
        github_token=github_token,
    )
    runs = _check_rows(payload.get(_WORKFLOW_RUNS_KEY))
    return frozenset(
        str(run.get("databaseId") or "")
        for run in runs
        if str(run.get("conclusion") or "").strip().upper() in _FAILED_CONCLUSIONS
    )


def _run_id_of(check: dict[str, Any]) -> str:
    """The workflow run a check belongs to, read from its details link; "" for non-Actions checks.

    The PR rollup (GraphQL) spells the link ``detailsUrl``; the REST check-runs
    listing spells it ``details_url``.
    """
    details_url = check.get("detailsUrl") or check.get("details_url") or ""
    match = _RUN_ID_IN_DETAILS_URL.search(str(details_url))
    return match.group(1) if match else ""


def _unexplained_skips(
    checks: list[dict[str, Any]], *, expected_skips: set[str], targeted_checks: frozenset[str]
) -> bool:
    """Whether any skipped check needs its workflow run's verdict to be classified."""
    for check in checks:
        if str(check.get("conclusion") or "").strip().upper() != _SKIPPED_CONCLUSION:
            continue
        name = _check_name(check)
        if name not in expected_skips and name not in targeted_checks:
            return True
    return False


def _verification_signature(
    checks: list[dict[str, Any]],
    workflow_signature: tuple[str, ...],
) -> tuple[str, ...]:
    return (*_check_signature(checks), *(f"workflow:{item}" for item in workflow_signature))


def _check_signature(checks: list[dict[str, Any]]) -> tuple[str, ...]:
    signatures = (
        "\x1f".join(
            (
                _check_name(check),
                str(check.get("status") or ""),
                str(check.get("conclusion") or ""),
                str(check.get("state") or ""),
            )
        )
        for check in checks
    )
    return tuple(sorted(signatures))


def check_failed(
    check: dict[str, Any],
    *,
    expected_skips: set[str],
    targeted_checks: frozenset[str] = frozenset(),
    failed_run_ids: frozenset[str] = frozenset(),
) -> bool:
    """Classify a GitHub check or commit status.

    A skipped check fails the verification only when it was one of the checks
    the repair set out to fix (skipped is not fixed) or when the workflow run
    it belongs to failed (a job skipped because an earlier job failed). A skip
    in a run that passed, or by a check outside Actions such as a deployment
    with nothing to deploy, is not a failure.
    """
    conclusion = str(check.get("conclusion") or "").strip().upper()
    state = str(check.get("state") or "").strip().upper()
    if conclusion == _SKIPPED_CONCLUSION:
        name = _check_name(check)
        if name in expected_skips:
            return False
        if name in targeted_checks:
            return True
        run_id = _run_id_of(check)
        return bool(run_id) and run_id in failed_run_ids
    return conclusion in _FAILED_CONCLUSIONS or state in _FAILED_STATES


def all_checks_settled(checks: Iterable[dict[str, Any]]) -> bool:
    """Whether every check has concluded, skipped ones included; False for none."""
    rows = list(checks)
    return bool(rows) and all(_check_is_terminal(check) for check in rows)


def _check_is_terminal(check: dict[str, Any]) -> bool:
    conclusion = str(check.get("conclusion") or "").strip().upper()
    state = str(check.get("state") or "").strip().upper()
    return (
        conclusion in _FAILED_CONCLUSIONS
        or conclusion in _PASSED_CONCLUSIONS
        or conclusion == _SKIPPED_CONCLUSION
        or state in _FAILED_STATES
        or state in _PASSED_STATES
    )


__all__ = [
    "CheckState",
    "CheckVerification",
    "all_checks_settled",
    "check_failed",
    "DEFAULT_CHECK_WAIT_SECONDS",
    "DEFAULT_HEAD_PROPAGATION_SECONDS",
    "DEFAULT_POLL_INTERVAL_SECONDS",
    "DEFAULT_REGISTRATION_SECONDS",
    "DEFAULT_SETTLE_SECONDS",
    "wait_for_branch_checks",
    "wait_for_pr_checks",
]
