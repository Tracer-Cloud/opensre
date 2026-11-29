# OpenSRE agent plugin

Skills for coding agents that need to install OpenSRE, extend it, wire CI
integrations, or investigate incidents. Guidance is grounded in the repository
docs; the skills name stable commands and point at those docs rather than
copying workflows that drift.

Primary marketplace entry:
[`.agents/plugins/marketplace.json`](../../.agents/plugins/marketplace.json).
Claude Code and Codex manifests live under this plugin for those agents.

## Install

Agents marketplace (any agent that reads `.agents/plugins/marketplace.json`):

```sh
# clone or point at Tracer-Cloud/opensre, add the marketplace, then install
# opensre@opensre
```

Codex:

```sh
codex plugin marketplace add Tracer-Cloud/opensre
codex plugin add opensre@opensre
```

Claude Code:

```sh
claude plugin marketplace add Tracer-Cloud/opensre
claude plugin install opensre@opensre
```

## Skills

| Skill | Use when |
| --- | --- |
| `setting-up-opensre` | Install, sign in, and start the interactive shell or headless CLI |
| `opensre-plugin-sdk` | Add a tool or integration in this repository |
| `ci-integrations` | Connect GitHub, GitLab, or Jenkins |
| `investigating-incidents` | Triage an incident with connected systems and optional runbooks |
