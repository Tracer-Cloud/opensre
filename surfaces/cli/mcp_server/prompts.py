"""Task prompts the OpenSRE MCP tools hand to the action agent.

Each prompt states the task and quotes the caller's values as data; the agent
still decides which tools to run. Values are JSON-quoted so a value containing
quotes or newlines cannot pose as further instructions.
"""

from __future__ import annotations

import json


def _quoted(value: str) -> str:
    return json.dumps(value.strip(), ensure_ascii=False)


def analyze_ci_reliability_prompt(repository: str, days: int) -> str:
    """Prompt for a read-only CI reliability report on one repository."""
    return (
        f"Analyze the CI/CD reliability of the GitHub repository {_quoted(repository)} "
        f"over the last {days} days. Report the failure rate, CI-caused versus "
        "code-caused failures, developer hours lost, and how long the default branch "
        "stayed red, then the top changes that would improve it. Read only; do not "
        "push, comment, or schedule anything."
    )


def diagnose_ci_failure_prompt(target: str) -> str:
    """Prompt for a read-only root-cause analysis of one failing CI target."""
    return (
        "Find out why CI failed for this target and how to fix it: "
        f"{_quoted(target)}. The target is a workflow run URL, a pull request "
        "(URL or owner/repo#number), or a branch. Read the failing jobs' logs, say "
        "whether the failure is caused by the code or by CI itself (flaky test, "
        "infrastructure, configuration), cite the log lines that show it, and "
        "propose the fix as a concrete change. Read only; do not push, comment, or "
        "rerun anything."
    )


def find_failing_ci_prompt(owner: str | None) -> str:
    """Prompt for a read-only scan of red pull requests and branches."""
    scope = (
        f"in the GitHub owner or repository {_quoted(owner)}"
        if owner and owner.strip()
        else "across every repository the connected GitHub account can see"
    )
    return (
        f"Which pull requests and branches currently have failing CI {scope}? "
        "List each with its repository, the failing checks, and a link. Read only."
    )


def fix_failing_ci_prompt(target: str, instructions: str | None) -> str:
    """Prompt to repair failing checks on one pull request or branch."""
    prompt = (
        f"Fix the failing CI checks on {_quoted(target)}. The target is a pull "
        "request (URL or owner/repo#number) or a branch. Push the fix to the pull "
        "request's branch, or to a new repair branch for a branch target, and report "
        "the commit and the resulting check results."
    )
    if instructions and instructions.strip():
        prompt += f" Additional instructions from the requester: {_quoted(instructions)}"
    return prompt


__all__ = [
    "analyze_ci_reliability_prompt",
    "diagnose_ci_failure_prompt",
    "find_failing_ci_prompt",
    "fix_failing_ci_prompt",
]
