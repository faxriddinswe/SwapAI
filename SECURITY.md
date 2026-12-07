# Security Policy

## Supported versions

| Version | Supported |
|---------|-----------|
| 0.x (pre-release, unreleased) | Best effort. Only the latest 0.x release or `main` receives fixes. |

This table is a placeholder and will be updated when 1.0 is released.

## Reporting a vulnerability

Please do NOT open a public issue for security problems.

Use GitHub private vulnerability reporting for this repository:

1. Go to https://github.com/faxriddinswe/SwapAI/security/advisories
2. Click "Report a vulnerability" and fill in the form.

(The maintainer must enable "Private vulnerability reporting" under Settings > Code security for this to work. If the button is missing, open a minimal public issue asking for a private contact channel, without any vulnerability details.)

Please include: affected version/commit, OS, reproduction steps, impact, and any suggested fix. Never include real API keys or tokens in a report; redact them.

## What to expect

This is a volunteer-run open-source project. We aim to acknowledge reports within about 7 days and to coordinate a fix and disclosure with you. These are goals, not guarantees.

## Scope

In scope: path confinement bypass, command-approval or deny-list bypass, secret leakage (logs, DB, HANDOFF.md, errors), prompt-injection paths that change config or run commands without approval, unsafe handling of provider credentials, supply-chain issues in our build/release.

Out of scope: vulnerabilities in the third-party provider CLIs (Claude Code, Codex CLI, Gemini CLI) or provider APIs themselves (report those upstream); attacks requiring an already-compromised local account with the same OS user; behaviour the user explicitly enabled (e.g. auto-approve or bypass modes).

## If you leaked a key

If you pasted an API key into an AI chat, a log, an issue, or a commit: revoke and rotate it at the provider immediately. See docs/security.md, section "Key hygiene".

See the full threat model in [docs/security.md](docs/security.md).
