---
name: opensre-plugin-sdk
description: >-
  Add or change an OpenSRE tool or integration using the repository contributor
  SDK (placement policy, registry discovery, definition of done). Use when the
  user asks to add a tool, vendor integration, or extend OpenSRE's capabilities
  in this codebase.
---

# OpenSRE plugin SDK

OpenSRE discovers agent tools from `integrations/<vendor>/tools/` and
`tools/`. Placement is about ownership, not discovery. Follow the in-repo
guides; do not invent a parallel registry.

Canonical docs in a Tracer-Cloud/opensre checkout:

- `docs/adding-tools-and-integrations.md` — definition of done
- `docs/tool-placement-policy.md` — where a tool package lives
- `docs/ARCHITECTURE.md` — package boundaries
- Root `AGENTS.md` and `CI.md` — repo-wide rules and local validation

## 1. Decide placement

Ask whether the tool's purpose depends on one external vendor:

1. **Single vendor** → `integrations/<vendor>/tools/<tool_name>_tool/`
2. **No vendor** → `tools/system/<tool_name>/`
3. **Spans 2+ vendor packages** → `tools/cross_vendor/<tool_name>/` (rare)
4. Shared CLI/REPL presentation only → `surfaces/shared/` (not a tool)

Never put new tools under a top-level `vendors/` or `services/` package.
`core/` and `integrations/` must not import from `surfaces/`.

## 2. Implement the tool package

- Prefer `@tool(...)` for lightweight tools; richer classes only when needed.
- Keep `__init__.py` as a small registry entrypoint; put validation, clients,
  and result shaping in sibling modules (`tool.py`, `models.py`, …).
- Fill metadata: `name`, `description`, `source`, `surfaces`, `requires`.
- `input_schema` must match runtime arguments.
- `is_available` is true only when the tool can actually run.
- Expected upstream failures return structured errors; log detail server-side.
- Secrets never leave through params, returns, or logs; run sensitive output
  through masking before return.
- Declare `side_effect_level`, approval fields, and `concurrency_safe` only
  when the contract fits.

Vendor tools under `integrations/<vendor>/tools/` are discovered once the
vendor path is listed in `INTEGRATION_TOOL_PACKAGES`
(`tools/registry_discovery.py`). System and cross-vendor tools declare
`TOOL_MODULES` in their package `__init__.py`.

## 3. Integration checklist (when adding a vendor)

Typical pieces under `integrations/<name>/`: client, config/constants, setup
and verify paths, tools, and user-facing docs under `docs/integrations/`.
Wire env-var names through `config/constants/`. Add focused tests for the
failure classes that matter (auth, empty payloads, upstream errors).

## 4. Docs and validation

- User-facing docs go in `docs/` (`.mdx` pages also need a `docs/docs.json`
  navigation entry).
- Run scoped checks from `CI.md` (`make pre-push` / focused pytest) before
  pushing.
- Do not add regex or keyword routing around the action agent; natural
  language intent stays with the model.

## 5. Optional tool `SKILL.md`

A tool may ship workflow guidance appended to its description. That is
**human-owned** under this repository's rules — propose text for a human to
apply; do not invent one-per-vendor stubs. See
`docs/adding-tools-and-integrations.md` and
`core/agent_harness/prompts/skills/AGENTS.md`.
