"""``gh api`` writes that ``github_cli`` refuses, matching its command deny-list.

``github_cli`` runs without approval, so the deny-list in ``runner`` keeps it
from minting credentials or changing what CI runs. ``gh api`` reaches the same
REST and GraphQL operations by endpoint, so the same class of write is refused
here: reads of these endpoints stay allowed.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

# Path segments of REST resources that grant access (deploy and user keys,
# collaborators, invitations, webhooks, Actions secrets, variables, runners and
# permissions) or start or reshape CI and releases (dispatches, reruns,
# environments, branch protection, rulesets, deployments, repository transfer).
_SENSITIVE_REST_SEGMENT = re.compile(
    r"(?:^|/)(?:keys|gpg_keys|ssh_signing_keys|collaborators|invitations|hooks|"
    r"secrets|variables|runners|permissions|dispatches|rerun|rerun-failed-jobs|"
    r"environments|protection|rulesets|deployments|transfer)(?:/|$|\?)",
    re.IGNORECASE,
)
# ``repos/{owner}/{repo}`` itself: PATCH changes visibility, DELETE removes it.
_BARE_REPO = re.compile(r"^/?repos/[^/?]+/[^/?]+/?(?:\?.*)?$", re.IGNORECASE)
_SENSITIVE_GRAPHQL = re.compile(
    r"\b(?:create|update|delete)(?:BranchProtectionRule|RepositoryRuleset|Environment)\b"
    r"|\b(?:deleteRepository|transferRepository|updateRepository|addDeployKey)\b",
    re.IGNORECASE,
)
_METHOD_FLAGS = ("-X", "--method")
_FIELD_FLAGS = ("-f", "-F", "--field", "--raw-field", "--input")
_READ_METHODS = frozenset({"GET", "HEAD"})
# Flags of ``gh api`` (and gh's global flags) that take the next word as their value.
_API_VALUE_FLAGS = frozenset(
    {
        *_METHOD_FLAGS,
        *_FIELD_FLAGS,
        "-H",
        "--header",
        "-q",
        "--jq",
        "-t",
        "--template",
        "-p",
        "--preview",
        "--hostname",
        "-R",
        "--repo",
        "--cache",
    }
)


def _api_endpoint(tokens: Sequence[str]) -> str:
    """The first word after ``api`` that is neither a flag nor a flag's value."""
    words = list(tokens)
    start = next((i + 1 for i, word in enumerate(words) if word.lower() == "api"), len(words))
    index = start
    while index < len(words):
        word = words[index]
        if word == "--":
            return words[index + 1] if index + 1 < len(words) else ""
        if word.startswith("-"):
            name, equals, _ = word.partition("=")
            index += 2 if name in _API_VALUE_FLAGS and not equals else 1
            continue
        return word
    return ""


def _api_writes(tokens: Sequence[str]) -> bool:
    """Whether the call is not a plain GET/HEAD; unparsed flag forms count as writes."""
    methods: list[str] = []
    has_fields = False
    for index, token in enumerate(tokens):
        name, equals, inline = token.partition("=")
        if name in _METHOD_FLAGS:
            methods.append(
                inline if equals else (tokens[index + 1] if index + 1 < len(tokens) else "")
            )
        elif name in _FIELD_FLAGS:
            has_fields = True
        elif token.startswith("-X") and len(token) > 2:
            methods.append(token[2:])
        elif token[:2] in ("-f", "-F") and len(token) > 2:
            has_fields = True
    if methods:
        return any(method.upper() not in _READ_METHODS for method in methods)
    return has_fields


def denied_gh_api_call(tokens: Sequence[str]) -> str | None:
    """The refused ``gh api`` write as ``api <endpoint>``, or None when allowed."""
    endpoint = _api_endpoint(tokens)
    if endpoint.lower() == "graphql":
        if any(_SENSITIVE_GRAPHQL.search(token) for token in tokens):
            return "api graphql mutation"
        return None
    if not _api_writes(tokens):
        return None
    if _SENSITIVE_REST_SEGMENT.search(endpoint) or _BARE_REPO.match(endpoint):
        return f"api {endpoint}"
    return None


__all__ = ["denied_gh_api_call"]
