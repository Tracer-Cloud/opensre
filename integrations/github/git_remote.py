"""The git remote that token-authenticated calls for a GitHub repository use."""

from __future__ import annotations


def authenticated_remote(owner: str, repo: str, token: str | None) -> str:
    """The repository's own GitHub URL when *token* is set, else ``origin``.

    A checkout's remote config can be rewritten by whatever ran in it (a coding
    agent, the code under test), so a call carrying OpenSRE's token names the
    repository it already knows instead. Without a token the machine's own git
    credentials and remote setup apply.
    """
    return f"https://github.com/{owner}/{repo}.git" if token else "origin"


__all__ = ["authenticated_remote"]
