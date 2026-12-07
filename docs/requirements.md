# SwapAI Requirements

Status: Phase 1 draft, revised after review and user decisions D1-D3. Items marked UNVERIFIED must be confirmed in Phase 2/5 (see `known-limitations.md`).

## 1. Purpose

SwapAI is a self-hosted terminal agent (Python 3.11+, Windows/macOS/Linux). It routes a user's work across AI providers they already have access to. When one provider reports a usage limit, SwapAI hands off to the next and continues with context.

Layers: UI -> Agent (orchestrator) -> Router (selection, cooldowns, failover) -> Backends. Side stores: Session store (SQLite), Handoff (HANDOFF.md + git).

Plain statements of v1 scope:
- v1 has NO unattended CLI failover until real limit samples are captured and rules are verified. Until then failover from a CLI backend is ask-first (ADR-0004).
- API-only fallback in `swapai run` without a TTY cannot write files or run commands (approval-gated). A task needing them fails with a clear, distinct exit code.

## 2. Permission levels (one enum used everywhere)

`read-only | ask | edit-restricted` (ADR-0008).
- CLI backends: `edit-restricted` is the default for edit tasks (edits only inside the project; e.g. Claude acceptEdits, Codex workspace-write: exact names UNVERIFIED until Phase 5).
- API-backend tools: `ask` by default, with a per-session allow-edits toggle.
- `bypassPermissions`, `yolo`, `danger-full-access` and equivalents are NEVER used and NOT offered as an opt-in.
- If a CLI cannot edit headlessly under `edit-restricted`, the run fails with a clear error. No silent escalation.

## 3. Functional requirements

### 3.1 CLI and REPL
- FR-01: `swapai` starts an interactive REPL in the current project folder.
- FR-02: `swapai run "<task>"` runs one task non-interactively with defined exit codes (table in Phase 2: ok, generic failure, untrusted project, auth, all-exhausted, unverified-limit-needs-ask, approval-needed).
- FR-03: `swapai init` creates `<project>/.swapai/`, adds it to `.gitignore` (with consent if `.gitignore` is tracked and dirty), then runs setup and offers `swapai trust`.
- FR-04: `swapai doctor` checks each backend (binary, version, auth, trust state, key present). `--probe` additionally sends a minimal real request (may consume quota, opt-in).
- FR-05: Slash commands: `/help /usage /status /backends /backend <n> /auto /continue /handoff /history /clear /exit`, plus `/rollback` (FR-72).
- FR-06: Streaming output rendered incrementally. Ctrl+C cancels via cancel token and kills the process tree.
- FR-07: `--wait` flag for `swapai run` and `/continue`: wait until the earliest cooldown ends. Without it, `swapai run` never waits silently.

### 3.2 Backends
- FR-10: One interface: `name`, `kind` (cli|api), `capabilities`, `is_available()`, `health()`, `run(task, context, cancel_token) -> Result` (streaming).
- FR-11: Typed errors `LimitError(reset_at=None)`, `AuthError`, `TransientError`, `BackendError`. Backends classify (via `limits.yaml`); the router never parses raw output.
- FR-12: CLI backends: Claude Code, Codex CLI. Gemini: the Gemini API is the supported path; Gemini CLI is experimental, off by default, API-key auth only, personal-OAuth blocked. Each CLI runs as a non-interactive subprocess with cwd = project root.
- FR-13: API backends: Gemini API, Groq, OpenRouter. An OpenAI-compatible adapter is enabled per provider only after verification (UNVERIFIED for all three).
- FR-14: Backends are enabled/disabled and prioritized in user config.
- FR-15: API tools `read_file`, `list_dir`, `search`, `write_file`, `run_command`, confined to the project root (resolved-path check, symlink-safe; `.swapai/` is readable so the handoff can be read, but never writable; credential files need approval to read and are never writable; files that execute code on the next command always need approval to write). Default level `ask`: writes and commands need approval, with a per-session allow-edits toggle.
- FR-16: CLI backends run at `edit-restricted` by default for edit tasks, `read-only` for Q&A. No bypass modes (section 2).

### 3.3 Router
- FR-20: Candidates = enabled AND available AND not in cooldown.
- FR-21: Filter by task type (code edit prefers CLI; Q&A may use API). Heuristic plus user override.
- FR-22: Sort by user priority first (lower number = tried first). Ties are broken by task type (for code edits, CLI backends with `code_edit` come first), then fewest recent failures, then name. An explicit user priority therefore always beats the task-type preference.
- FR-23: `LimitError` -> cooldown until `reset_at` or default, write handoff, next.
- FR-24: `TransientError` -> limited retries, exponential backoff with jitter.
- FR-25: `AuthError` -> disable for the session and tell the user how to fix.
- FR-26: All exhausted -> show earliest reset and offer to wait (see FR-07).
- FR-27: Cooldowns persist across restarts (global DB).

### 3.4 Context and handoff
- FR-30: Provider-agnostic history `[{role, content, meta}]` in SQLite.
- FR-31: API backends get trimmed/summarized history (ADR-0009).
- FR-32: CLI backends get context via working tree, git, and `.swapai/HANDOFF.md`, with a fixed prompt telling them to read it.
- FR-33: Before every switch, checkpoint to hidden refs `refs/swapai/` with no commits on the user's branch (ADR-0003). Snapshot respects `.gitignore`, `.git/info/exclude`, a sensitive-path deny list, and size/count caps with warnings. Non-git projects: checkpoint skipped with a warning (HANDOFF.md only, no file copy).
- FR-34: HANDOFF.md (`.swapai/HANDOFF.md`, gitignored) is generated from structured data (goal, done, remaining, decisions, how to run/test), not from model free text. HANDOFF.md and TASK.md are an untrusted instruction channel (ADR-0003). In `swapai run` there is no pre-handoff user review: auto-failover happens only with a fully structured handoff and no permission increase, otherwise the run asks (TTY) or fails with a distinct exit code.
- FR-35: Detect half-finished work via git status/diff and include it in the handoff.
- FR-36: Git commands run hardened: scrubbed `GIT_*` env, `-c core.fsmonitor=false`, hooks and filters disabled, temp index seeded by `read-tree HEAD`, unborn-repo and detached-HEAD handled (ADR-0003).

### 3.5 Limit detection
- FR-40: Rules live in `limits.yaml` (exit codes, regexes, HTTP status, headers), never hardcoded.
- FR-41: Rules carry `verified` flag and provenance. Unverified rules never trigger unattended failover.
- FR-42: `swapai limits record` saves a redacted sample of a real limit event for rule verification. `doctor --probe` is opt-in.

### 3.6 Storage, config, secrets
- FR-50: Per-project `<project>/.swapai/` (DB, HANDOFF.md, TASK.md, logs), auto-gitignored. Contents are untrusted and advisory only.
- FR-51: User config in the OS config dir via `platformdirs`. Trust grants and cooldowns are authoritative in the global DB only.
- FR-52: Secrets lookup order: environment variable, then OS keychain via `keyring`. No plaintext `.env` or file fallback anywhere. Keys never in project folders.
- FR-53: `swapai auth set|clear <provider>` manages keychain entries (hidden input, never argv).
- FR-54: `swapai gc` prunes old `refs/swapai/*` and old logs/history after confirmation.

### 3.7 Trust and security
- FR-60: One account per provider: one config entry per provider, without reading credentials. The Claude-CLI + Anthropic-API-key edge case is user responsibility and documented (ADR-0005).
- FR-61: Never read, copy, or proxy provider CLIs' OAuth credentials.
- FR-62: README ToS disclaimer. Warn on first use of a free-tier API backend that data may be used for training.
- FR-63: One trust gate: `swapai trust [--status|--revoke]`. Grants stored in the global DB. A CLI trust flag (e.g. Gemini `--skip-trust`) is passed only after explicit per-project user consent. `swapai run` never prompts for trust and fails if untrusted (ADR-0008).
- FR-64: `--allow-broad-root` required to run CLI backends with cwd at or above `$HOME` or filesystem root.
- FR-65: Redact-at-write for all stored content, including `approvals.args_json` (ADR-0002, ADR-0005).
- FR-66: Input-side key detection: user-pasted key-like strings are detected and masked before storage, with a warning (ADR-0005). Best-effort.
- FR-67: Per-backend child environment allow-lists (UNVERIFIED, Phase 2/5). Over-scrubbing risk noted.
- FR-68: HTTP host allow-list and redirect policy for API backends: requests only to configured provider hosts over HTTPS, redirects to other hosts refused, auth headers never forwarded cross-host (details in security.md).
- FR-69: Strip terminal escape sequences from model/CLI/tool output before display and storage, except SwapAI's own styling.
- FR-72: `/rollback`: non-destructive restore from a checkpoint (safety snapshot, diff summary, explicit confirmation) (ADR-0003). Unavailable for non-git projects.

## 4. Non-functional requirements
- NFR-01: Python 3.11+. Windows/macOS behavior UNVERIFIED until CI covers them.
- NFR-02: `mypy --strict` on `core/`, `ruff` clean.
- NFR-03: pytest with fake backends and fake CLIs. Coverage >= 80% on core and security modules.
- NFR-04: Structured, rotating, redacted logs under `.swapai/logs/`.
- NFR-05: Modules under about 400 lines.
- NFR-06: No telemetry. Network only to configured providers.
- NFR-07: Cancellation kills the whole child process tree within 5 s on all three OSes (target).
- NFR-08: Startup under 1 s with no network calls.
- NFR-09: Versioned config and DB schemas with migrations.
- NFR-10: argv-list subprocess only (no `shell=True`), path confinement, approval gates.

## 5. Out of scope
- Multi-account rotation or quota pooling for one provider.
- Reading or reusing provider CLIs' OAuth tokens.
- GUI, web UI, IDE plugin, proxy/server for other users.
- Bypass or yolo permission modes, in any form.
- Plaintext secret storage.
- File-copy backups of non-git projects.
- Parallel multi-backend execution of one task.

## 6. Assumptions
- A1: Users install and log in to provider CLIs themselves (Windows/macOS UNVERIFIED).
- A2: Projects are usually git repos. Non-git is degraded (no checkpoint).
- A3: CLIs can edit headlessly at `edit-restricted`. UNVERIFIED, Phase 5 verifies. Failure is a clear error.
- A4: Limit signals are discoverable. All providers' limit output is UNVERIFIED. This is the largest risk.
- A5: Free-tier API quotas suffice for Q&A-grade work.

## 7. Traceability

Owning ADR for each requirement. `security.md` sections are owned by the security reviewer; the mapping is by topic and will be completed when that file is final (column shows the expected topic).

| Requirement | Owning ADR | security.md topic |
|---|---|---|
| FR-01..06 CLI/REPL | ADR-0006 | terminal output |
| FR-07 `--wait`, FR-20..27 router/backoff/wait | ADR-0004 (limits), router design in Phase 2 | - |
| FR-10..14 backend contract | ADR-0001, ADR-0007 | process isolation |
| FR-12 Gemini positioning | ADR-0008 | - |
| FR-15, FR-16 tools/permissions | ADR-0008 | tool confinement |
| FR-30, FR-31 history trimming | ADR-0002, ADR-0009 | - |
| FR-32..36 handoff/git | ADR-0003 | git hardening, untrusted channel |
| FR-40..42 limits, `limits record` | ADR-0004 | - |
| FR-50, FR-51 storage/config | ADR-0002, ADR-0001 | untrusted `.swapai/` |
| FR-52, FR-53, FR-65, FR-66, FR-67 secrets/redaction | ADR-0005 | secrets |
| FR-54 `swapai gc`, FR-72 `/rollback` | ADR-0003 | - |
| FR-60, FR-61, FR-62 compliance | ADR-0005, ADR-0008 | compliance |
| FR-63, FR-64 trust gate, broad root | ADR-0008 | trust |
| FR-68 HTTP allow-list/redirects | Phase 2 design (API backends), ADR-0001 (httpx) | network policy |
| FR-69 escape stripping | ADR-0006, ADR-0007 | terminal output |
| NFR-01..09 | ADR-0001, ADR-0006, ADR-0007 | - |
| NFR-10 | ADR-0007, ADR-0008 | process isolation |

## OPEN DECISIONS FOR THE USER

Decided already: D1 restricted edit mode (no bypass), D2 hidden refs with no file copy for non-git, D3 env then keychain only.

1. CLI framework (ADR-0001). Default: typer, with the command layer thin enough to swap to argparse.
2. REPL library (ADR-0006). Default: prompt_toolkit + rich, `input()` fallback.
3. Gemini positioning confirmation (ADR-0008). Default: Gemini API supported, Gemini CLI experimental and off by default.
4. Whether the per-session "allow edits" toggle for API tools exists in v1. Default: yes, confined to the project root, `run_command` still asks.
5. Behavior when all backends are exhausted. Default: show earliest reset and ask, never wait silently without `--wait`.
6. Minimum OS matrix for v1. Default: Linux and macOS in CI, Windows best-effort with a CI job.
7. Snapshot caps and retention defaults (5 MiB per file, 5000 files, retention period). Default: as written in ADR-0003, tune in Phase 2.
8. History summarization may consume provider quota (ADR-0009). Default: lazy, on overflow only, deterministic fallback when the backend is limited.
