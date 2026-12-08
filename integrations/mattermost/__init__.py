"""Mattermost integration package."""

from __future__ import annotations

from integrations.mattermost.config import classify
from integrations.mattermost.credentials import load_credentials_from_env
from integrations.mattermost.setup import MATTERMOST_SETUP

__all__ = [
    "MATTERMOST_SETUP",
    "classify",
    "load_credentials_from_env",
]
