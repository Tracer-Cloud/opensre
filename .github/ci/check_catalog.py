"""Quality commands shared by local validation and GitHub Actions."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

# Windows CreateProcess caps the command line at 32,767 characters; stay well
# below that (and POSIX ARG_MAX) when passing changed Python paths to Ruff.
_MAX_QUICK_CHECK_COMMAND_CHARS = 16_000


@dataclass(frozen=True)
class Check:
    """One isolated Python process in a quality group."""

    name: str
    group: str
    args: tuple[str, ...]


def _batch_paths(
    paths: tuple[str, ...],
    *,
    prefix: tuple[str, ...],
    max_chars: int,
) -> tuple[tuple[str, ...], ...]:
    """Split file arguments into command-line-safe batches while preserving order."""
    # Reserve space for the Python executable path, prefix flags, and per-arg quoting.
    prefix_chars = sum(len(arg) + 3 for arg in prefix) + 256
    batches: list[tuple[str, ...]] = []
    current: list[str] = []
    current_chars = prefix_chars
    for path in paths:
        item_chars = len(path) + 3
        if current and current_chars + item_chars > max_chars:
            batches.append(tuple(current))
            current = [path]
            current_chars = prefix_chars + item_chars
        else:
            current.append(path)
            current_chars += item_chars
    if current:
        batches.append(tuple(current))
    return tuple(batches)


def _batched_ruff_checks(
    name: str,
    prefix: tuple[str, ...],
    paths: tuple[str, ...],
    *,
    max_command_chars: int,
) -> list[Check]:
    """Build one Check per command-line-safe batch of Ruff target paths."""
    batches = _batch_paths(paths, prefix=prefix, max_chars=max_command_chars)
    single = len(batches) == 1
    return [
        Check(name if single else f"{name}-{index}", "static", (*prefix, *batch))
        for index, batch in enumerate(batches, start=1)
    ]


def quick_checks(
    changed: list[str],
    *,
    root: Path,
    max_command_chars: int = _MAX_QUICK_CHECK_COMMAND_CHARS,
) -> tuple[Check, ...]:
    """Select read-only Ruff commands for existing changed Python files."""
    paths = tuple(
        path for path in changed if Path(path).suffix in {".py", ".pyi"} and (root / path).is_file()
    )
    if not paths:
        return ()
    specs = (
        ("lint", ("-m", "ruff", "check", "--")),
        ("format", ("-m", "ruff", "format", "--check", "--")),
    )
    checks: list[Check] = []
    for name, prefix in specs:
        checks.extend(
            _batched_ruff_checks(name, prefix, paths, max_command_chars=max_command_chars)
        )
    return tuple(checks)


def quality_checks() -> tuple[Check, ...]:
    """Return the mandatory checks, including contracts spanning package boundaries."""
    sources = (
        "config",
        "core",
        "gateway",
        "integrations",
        "infrastructure",
        "surfaces",
        "tools",
    )
    lint_paths = (*sources, "tests", ".github/ci")
    return (
        Check("lint", "static", ("-m", "ruff", "check", *lint_paths)),
        Check("format", "static", ("-m", "ruff", "format", "--check", *lint_paths)),
        Check("imports", "static", (".github/ci/check_imports.py",)),
        Check(
            "integration-registry",
            "static",
            (
                "-m",
                "pytest",
                "-q",
                "tests/integrations/test_verification_registry.py",
                "tests/integrations/test_registry.py",
            ),
        ),
        Check(
            "tool-registry", "static", ("-m", "pytest", "-q", "tests/tools/test_registry_index.py")
        ),
        Check(
            "global-contracts",
            "static",
            (
                "-m",
                "pytest",
                "-q",
                "tests/core/agent/test_tool_registry.py",
                "tests/shared",
                "tests/quality",
            ),
        ),
        Check("types", "types", ("-m", "mypy", *sources, ".github/ci")),
        Check(
            "tool-contracts", "types", ("-m", "pytest", "-q", "tests/core/tool/test_contracts.py")
        ),
    )
