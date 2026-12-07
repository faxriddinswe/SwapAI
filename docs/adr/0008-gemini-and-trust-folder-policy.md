# ADR-0008: Gemini handling, trust gate, and permission levels

Status: Proposed. Permission policy accepted by the user (D1).

## Context
Verified (Phase 0, Gemini CLI 0.72.0):
- Headless in an untrusted folder exits 55. The CLI offers `--skip-trust` (verified in `--help`). The error message also names the env var `GEMINI_CLI_TRUST_WORKSPACE=true`: documented in the CLI error message, behavior not tested.
- No auth gives JSON error code 41, exit 41.
- Personal Google OAuth login is BLOCKED by Google ("client no longer supported for Gemini Code Assist for individuals"), exit 1.
- Claude Code `-p` skips the workspace trust dialog (help text: verified).

Gemini CLI success and limit output, and Gemini API generateContent/streaming/tool calling/429 behavior, are UNVERIFIED.

Compliance: SwapAI must not extract or reuse CLI OAuth tokens (FR-61), so the blocked personal OAuth path is not worked around.

## Part 1: Gemini positioning (single statement used everywhere)
Gemini API is the supported path. Gemini CLI is experimental, off by default, API-key auth only, and personal-OAuth is blocked. The Gemini API backend uses native generateContent first. The OpenAI-compatible endpoint is considered only after verification (UNVERIFIED). A free-tier data-use warning is shown when enabling a free-tier backend (FR-62). `doctor` explains the OAuth block when it sees exit 1 with that message (rule in `limits.yaml`, `classify: auth`, not a limit).

## Part 2: Permission levels (one enum, used everywhere)
`read-only | ask | edit-restricted`

- `read-only`: the backend may read the project, not modify files or run mutating commands.
- `ask`: every write or command needs interactive approval. Default for API-backend tools, with a per-session "allow edits" toggle that raises the session to `edit-restricted` semantics for API tools (writes confined to the project root; `run_command` still asks).
- `edit-restricted`: the backend may edit files inside the project only. Default for CLI edit tasks.

Mapping to CLI flags (names UNVERIFIED until Phase 5 where not stated otherwise):
- Claude: `edit-restricted` is expected to be `--permission-mode acceptEdits` (the flag and that choice appear in help: verified. The help list was truncated, so the full list is UNVERIFIED. Behavior under headless `-p` is UNVERIFIED).
- Codex: `edit-restricted` is expected to be `-s workspace-write` (the `-s/--sandbox` flag is verified, the value name is UNVERIFIED).
- Gemini CLI: expected `--approval-mode auto_edit` (value appears in help: verified, behavior UNVERIFIED).

Never used and not offered as an opt-in: `bypassPermissions`, `yolo`, `danger-full-access` or any equivalent. If a CLI cannot edit headlessly under `edit-restricted`, the run fails with a clear error naming the backend and the reason. There is no silent escalation to a higher level, and the router will not retry the same task with broader permissions.

## Part 3: One trust gate
Consolidates the earlier consent flow, the untrusted-repo mode (ADR-0003), and CLI trust flags into one gate.

- Command: `swapai trust` (also invoked from `swapai init`). Subcommands: `swapai trust` (grant for current project, interactive), `swapai trust --status`, `swapai trust --revoke`.
- Authoritative store: the user-level global DB (ADR-0002, table `trust`), keyed by (realpath of project, backend or "git", hash of realpath + `.git` identity as best-effort). Any file under project `.swapai/` is untrusted and advisory only: a CLI child with write access can edit it. SwapAI never reads a grant from the project folder.
- An untrusted project means: SwapAI will not run any CLI backend, will not run git commands that could execute repo-configured programs beyond the hardened read-only set (ADR-0003), and API tools stay at `read-only`/`ask`. `is_available()` returns false with reason "untrusted folder".
- Grant requires explicit interactive per-project user consent that states what is granted ("this tool can read and modify files in <path>, at level edit-restricted"). `swapai run` never prompts for trust: it fails with a distinct exit code if the project is untrusted.
- A CLI's own trust flag (Gemini `--skip-trust`, or its env var) is passed only after that explicit per-project consent, and only for that run. It is never passed automatically or by default.
- Refuse CLI backends with cwd at or above `$HOME` or the filesystem root unless `--allow-broad-root` is given.
- Gemini exit 55 maps to a `config` classification with remediation text (not limit, not auth). Exit 41 maps to `AuthError`.
- Consent is revoked if the project realpath changes or the `.git` identity changes.
- Since Claude `-p` skips its own trust dialog, SwapAI's gate is the only trust gate for Claude and applies uniformly to all CLI backends.

## Consequences
- One-time friction per project, deliberate.
- Moving or renaming a project requires re-trusting.
- Some headless CLI edit modes may not work as hoped. Phase 5 verifies each, and the failure mode is a clear error, not escalation.
