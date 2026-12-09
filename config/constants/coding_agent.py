"""Coding-agent environment names shared by its config and the deployment image."""

from __future__ import annotations

#: Which sandbox the coding agent runs its commands in. ``agent`` (the default)
#: keeps the agent's own sandbox; ``host`` hands the agent the whole process
#: environment because the host is already an isolated container that cannot
#: create the namespaces the agent's sandbox needs (Fargate).
CODING_AGENT_SANDBOX_ENV = "CODING_AGENT_SANDBOX"
CODING_AGENT_SANDBOX_AGENT = "agent"
CODING_AGENT_SANDBOX_HOST = "host"

#: Codex reads its config, plugins, MCP servers and skills from this directory
#: (default ``~/.codex``). A hosted-route run points it at a fresh minimal home.
CODEX_HOME_ENV = "CODEX_HOME"
#: Name prefix of the per-run temporary ``CODEX_HOME`` a hosted-route run gets.
CODEX_ISOLATED_HOME_PREFIX = "opensre-codex-home-"

#: Pi CLI reads its agent config and ``auth.json`` from this directory
#: (default ``~/.pi/agent``).
PI_CODING_AGENT_DIR_ENV = "PI_CODING_AGENT_DIR"
#: Legacy fallback names honored by OpenSRE's Pi adapter for existing setups.
PI_AGENT_DIR_ENV = "PI_AGENT_DIR"
PI_CONFIG_DIR_ENV = "PI_CONFIG_DIR"

#: Kimi Code CLI reads ``config.toml`` and its login token from this directory
#: (default ``~/.kimi-code``).
KIMI_CODE_HOME_ENV = "KIMI_CODE_HOME"
#: With both set, Kimi Code runs that model with that key and needs no config file.
KIMI_MODEL_NAME_ENV = "KIMI_MODEL_NAME"
KIMI_MODEL_API_KEY_ENV = "KIMI_MODEL_API_KEY"

__all__ = [
    "CODEX_HOME_ENV",
    "CODEX_ISOLATED_HOME_PREFIX",
    "CODING_AGENT_SANDBOX_AGENT",
    "CODING_AGENT_SANDBOX_ENV",
    "CODING_AGENT_SANDBOX_HOST",
    "KIMI_CODE_HOME_ENV",
    "KIMI_MODEL_API_KEY_ENV",
    "KIMI_MODEL_NAME_ENV",
    "PI_AGENT_DIR_ENV",
    "PI_CODING_AGENT_DIR_ENV",
    "PI_CONFIG_DIR_ENV",
]
