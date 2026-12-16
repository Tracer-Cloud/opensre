"""Find the GitHub CLI, and say how to install it when it is missing."""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

from config.constants.github import WINDOWS_PROGRAM_ROOT_ENVS

#: Where the Windows installer puts ``gh`` under its program folder.
_WINDOWS_PATH = ("GitHub CLI", "gh.exe")
_INSTALL = {
    "win32": "Install it with `winget install --id GitHub.cli`",
    "darwin": "Install it with `brew install gh`",
}
_INSTALL_ELSEWHERE = "Install it from https://cli.github.com"


def find_gh() -> str | None:
    """The command that runs ``gh``, or ``None`` when it is not installed.

    A Windows install reaches only terminals opened after it, so a running
    session also looks where the installer puts the binary.
    """
    if shutil.which("gh") is not None:
        return "gh"
    if sys.platform != "win32":
        return None
    for root in filter(None, map(os.environ.get, WINDOWS_PROGRAM_ROOT_ENVS)):
        candidate = Path(root, *_WINDOWS_PATH)
        if candidate.is_file():
            return str(candidate)
    return None


def gh_missing_message() -> str:
    """What to tell the user when :func:`find_gh` found nothing."""
    install = _INSTALL.get(sys.platform, _INSTALL_ELSEWHERE)
    return f"The GitHub CLI (`gh`) is not installed or not on PATH. {install}, then try again."


__all__ = ["find_gh", "gh_missing_message"]
