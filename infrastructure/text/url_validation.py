"""Shared URL validation helpers."""

from __future__ import annotations

import re
from ipaddress import ip_address
from urllib.parse import quote, urlparse

_MAX_PATH_SEGMENT_LEN = 256


def is_loopback_host(host: str) -> bool:
    """Return True when ``host`` identifies localhost or a loopback IP."""
    normalized = host.strip().strip("[]").lower()
    if normalized == "localhost":
        return True
    try:
        return ip_address(normalized).is_loopback
    except ValueError:
        return False


def validate_https_or_loopback_http_url(
    value: str,
    *,
    service_name: str,
    field_name: str = "base_url",
) -> str:
    """Allow HTTPS URLs, plus plaintext HTTP only for loopback targets."""
    if not value:
        return ""

    parsed = urlparse(value)
    scheme = parsed.scheme.lower()
    if scheme == "https" and parsed.netloc:
        return value
    if scheme == "http" and parsed.netloc and is_loopback_host(parsed.hostname or ""):
        return value
    raise ValueError(
        f"{service_name} {field_name} must use https:// unless targeting localhost/loopback."
    )


def safe_path_segment(
    raw: object,
    *,
    label: str,
    pattern: re.Pattern[str] | None = None,
    max_length: int = _MAX_PATH_SEGMENT_LEN,
) -> str:
    """Return ``raw`` as exactly one URL path segment, or raise ``ValueError``.

    Model-written ids go into REST paths; an unquoted ``/`` or ``..`` there moves
    the request to another endpoint. Empty, ``.``, ``..`` and over-long values are
    rejected. With ``pattern`` the stripped value must fully match it and is returned
    as is; otherwise it is percent-encoded with no safe characters.
    """
    cleaned = str(raw if raw is not None else "").strip()
    if cleaned in {"", ".", ".."} or len(cleaned) > max_length:
        raise ValueError(f"Invalid {label}: {cleaned[:max_length]!r}.")
    if pattern is None:
        return quote(cleaned, safe="")
    if ".." in cleaned or not pattern.fullmatch(cleaned):
        raise ValueError(f"Invalid {label}: {cleaned!r}.")
    return cleaned
