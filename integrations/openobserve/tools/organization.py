"""The OpenObserve organization as one segment of the API request path.

Anything else in it (``/``, ``?``, ``..``) would send the stored credentials to
a different endpoint than the tool is intended to query.
"""

from __future__ import annotations

import re

_ORGANIZATION_NAME = re.compile(r"[A-Za-z0-9_-]+")


def is_organization_name(name: str) -> bool:
    """Whether ``name`` is a plain organization name that is safe as a path segment."""
    return bool(_ORGANIZATION_NAME.fullmatch(name))


def normalize_organization_name(name: str) -> str:
    """Trim a configured organization name, using the default for blank names."""
    return (name or "").strip() or "default"


def organization_endpoint(base_url: str, name: str, path: str) -> str:
    """Build an API URL only if the normalized organization is one plain segment."""
    if not is_organization_name(name):
        raise ValueError(
            "OpenObserve organization must be a plain name (letters, digits, '_' or '-')."
        )
    return f"{base_url}/api/{name}/{path}"


__all__ = ["is_organization_name", "normalize_organization_name", "organization_endpoint"]
