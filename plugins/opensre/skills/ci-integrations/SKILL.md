---
name: ci-integrations
description: >-
  Connect GitHub, GitLab, or Jenkins to OpenSRE for CI, merge requests, builds,
  and change correlation. Use when the user asks to wire those integrations,
  verify CI access, or correlate failed builds with incidents.
---

# GitHub, GitLab, and Jenkins

Ground truth lives in the OpenSRE docs. Prefer `opensre integrations setup`
and verify over hand-editing secrets into random files.

- GitHub: https://www.opensre.com/docs/integrations/code/github
- GitLab: https://www.opensre.com/docs/integrations/code/gitlab
- Jenkins: https://www.opensre.com/docs/integrations/code/jenkins

## GitHub

Connect in the OpenSRE app at https://app.opensre.com → Integrations (browser
sign-in or the app token form). Then:

```bash
opensre integrations setup github
opensre integrations verify github
```

Local `GITHUB_TOKEN` / `GH_TOKEN` alone do **not** authorize agent GitHub tools;
the app connection does. For multiple connections:

```bash
opensre integrations list
opensre --github-connection-id <UUID>
```

Once connected, the action agent uses `github_cli` (authenticated `gh`) for
issues, PRs, Actions, and API work. Related surfaces: GitHub Actions tools,
CI fix (`fix_github_pr_ci`), security fix, and workflow digests — see the
GitHub docs above and https://www.opensre.com/docs/cicd/overview.

## GitLab

```bash
opensre integrations setup gitlab
```

Prompted values:

- **GitLab base URL** — `https://gitlab.com/api/v4` or your self-hosted
  `https://gitlab.example.com/api/v4`
- **Access token** — Personal or Project Access Token with `read_api`
  (`api` only if MR write-back is enabled)

Or env vars: `GITLAB_ACCESS_TOKEN`, optional `GITLAB_BASE_URL`,
`GITLAB_PROJECT_ID`, `GITLAB_REF`, `GITLAB_FILE_PATH`.

Tools include `list_gitlab_mrs`, `list_gitlab_commits`,
`list_gitlab_pipelines`, and `get_gitlab_file`. Do not pass URL/token as tool
arguments; they come from the integration config.

## Jenkins

```bash
opensre integrations setup jenkins
opensre integrations verify jenkins
```

Required: Jenkins URL, username, and an **API token** (not the account
password). Env vars: `JENKINS_URL`, `JENKINS_USER`, `JENKINS_API_TOKEN`.

Folder jobs use the full path (for example `team/payment-service`). Typical
tools: `list_jenkins_jobs`, `list_jenkins_running_builds`,
`list_jenkins_builds`, `get_jenkins_pipeline_stages`, `get_jenkins_build_log`.

Use Jenkins to answer whether a recent build or deploy coincides with an
alert — correlate, then dig into the failing stage/log.

## Shared commands

```bash
opensre integrations list
opensre integrations show <name>
opensre integrations verify <name>
opensre integrations remove <name>
```

In the interactive shell, `/integrations` and `/verify` cover the same ground.
