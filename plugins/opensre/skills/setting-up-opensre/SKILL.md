---
name: setting-up-opensre
description: >-
  Install and start the OpenSRE reliability agent (curl or PowerShell installer,
  sign-in, interactive shell, or headless ask). Use when the user asks to set up
  OpenSRE, run opensre, or get the local reliability agent working.
---

# Setting up OpenSRE

OpenSRE is an open-source CI/CD and incident reliability agent. Prefer the
published installer and the live docs over guessing from source.

Canonical docs:

- https://www.opensre.com/docs/getting-started/quickstart
- https://www.opensre.com/docs/install/install-local
- Repository: https://github.com/Tracer-Cloud/opensre

## 1. Install the CLI

macOS / Linux:

```bash
curl -fsSL https://install.opensre.com | bash -s -- -dc
```

Windows PowerShell:

```powershell
& ([scriptblock]::Create((irm https://install.opensre.com/install.ps1))) -dc
```

Prebuilt Linux binaries need **glibc 2.35+** (Ubuntu 22.04+ or comparable).
Alpine/musl is unsupported. See the Linux install guide if the binary will not
run.

Contributors working from a source checkout use `make install` and `uv run
opensre` instead of the curl installer (see `SETUP.md` in the repo).

## 2. Start and sign in

```bash
opensre
```

On first launch, choose **Sign in or create account**. Signing in activates the
OpenSRE-hosted model, so no LLM API key is required for the default path.

Over SSH or on a headless server, OpenSRE prints a link and asks for a
one-time code (`opensre account login --paste-code` if you need to force that
path). Paste the code only into the terminal that started the sign-in.

If the shell asks to **Connect GitHub to continue**, open the dashboard link,
connect GitHub there, then choose **I've connected GitHub, continue**.

## 3. Pick a first task

The onboarding menu offers CI health automation, a 30-day CI analytics report,
or skipping straight to the prompt. Type `/demo` later to reopen it, or start
with `opensre --skip-onboarding` to skip it.

## 4. Run a turn

Interactive shell (TTY required):

```bash
opensre
```

One-shot headless turn:

```bash
opensre ask "why did checkout latency increase today?"
```

Useful slash commands once the shell is open: `/help`, `/status`,
`/integrations list`, `/verify`, `/exit`.

## 5. More setup

- Integrations: `opensre integrations setup` then `opensre integrations verify`
- Update: `opensre update`
- Full install matrix and troubleshooting:
  https://www.opensre.com/docs/install/install-local
