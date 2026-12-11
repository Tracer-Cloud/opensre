"""Feishu / Lark integration package facade."""

from __future__ import annotations

from integrations.feishu.config import classify
from integrations.feishu.credentials import load_credentials_from_env
from integrations.feishu.setup import FEISHU_SETUP

__all__ = [
    "FEISHU_SETUP",
    "classify",
    "load_credentials_from_env",
]
