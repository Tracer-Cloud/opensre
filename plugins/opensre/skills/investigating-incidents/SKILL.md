---
name: investigating-incidents
description: >-
  Investigate production incidents with OpenSRE using connected monitoring,
  cloud, and code integrations, plus optional organization-owned runbooks. Use
  when the user pastes an alert, asks why a service is broken, or wants
  runbook-guided triage.
---

# Investigating incidents with OpenSRE

OpenSRE investigates in plain language across the integrations you connected.
It is not a keyword router: describe the symptom and let the agent pick tools.

Docs:

- Quickstart: https://www.opensre.com/docs/getting-started/quickstart
- Features / integrations: https://www.opensre.com/docs/getting-started/features
- Runbook-guided investigations:
  https://www.opensre.com/docs/integrations/incidents/runbook-guided-investigations
- Integrations index: https://www.opensre.com/docs/integrations

## 1. Prerequisites

Before a serious incident:

```bash
opensre integrations list
opensre integrations verify
```

Connect the systems that own the symptom (for example Datadog, Grafana,
Kubernetes/EKS, CloudWatch, Sentry, GitHub, Slack). Missing credentials should
be reported honestly — do not invent metrics or logs.

## 2. Start an investigation

Interactive:

```bash
opensre
```

Then paste alert text or ask, for example: *Why is checkout-api p99 latency
up since 14:00 UTC?*

Headless:

```bash
opensre ask "why is checkout-api slow?"
```

Prefer registered tools over raw shell for vendor APIs. Mutations keep their
normal approval gates.

## 3. Optional runbook guidance

When the organization hosts trusted Markdown runbooks on GitHub:

```bash
opensre integrations setup github
opensre integrations verify github
opensre runbooks add github \
  --name platform-runbooks \
  --repo acme/operations \
  --ref main \
  --manifest .opensre/runbooks.yaml
opensre runbooks verify platform-runbooks
```

Selection order: explicit runbook URL, then exact manifest match on
`alertname` / `service` / labels. Runbooks steer diagnostics; they do not
override safety policy. Cite the commit-pinned URL in the answer. On
ambiguous matches, ask the user — do not guess.

Bundled demo (from a checkout of Tracer-Cloud/opensre):

```bash
opensre runbooks add github \
  --name opensre-demo \
  --repo Tracer-Cloud/opensre \
  --ref main \
  --manifest docs/snippets/runbooks/demo-manifest.yaml
```

## 4. Answer shape

Separate observed evidence from hypotheses. Name which tools and time ranges
were checked, what could not be verified (missing integration, empty results),
and any remediation that still needs approval. For CI-shaped failures, also
consider the CI/CD docs at https://www.opensre.com/docs/cicd/overview.
