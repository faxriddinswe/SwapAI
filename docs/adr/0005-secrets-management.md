# ADR-0005: Secrets management

Status: Accepted by the user (D3): env var, then OS keychain only. No plaintext file fallback.

## Context
API backends need user-owned keys (Gemini API, Groq, OpenRouter). Keys must not land in project folders, git, logs, prompts, or SwapAI's SQLite DBs. SwapAI must never read the OAuth credentials of provider CLIs (FR-61). CLI backends authenticate themselves.

## Options
- A. Plain config file (chmod 600): plaintext on disk. Rejected.
- B. OS keychain via `keyring` (macOS Keychain, Windows Credential Locker, Linux Secret Service/KWallet). On headless Linux no backend may be usable and `keyring` may raise or use a failing backend (UNVERIFIED, test in Phase 2).
- C. Environment variables: universal, works headless and in CI.
- D. `.env` or other plaintext file (user-level or project-level): rejected. A project `.env` risks commits, and a user-level one is still plaintext.
- E. Encrypted file with passphrase: more code and UX burden. Not in v1.

## Decision
Lookup order per provider key: (1) environment variable, (2) OS keychain. Nothing else, and no code path reads or writes a `.env` or any plaintext secrets file.

- Env var names per provider (e.g. `GROQ_API_KEY`) are UNVERIFIED, check each provider's convention.
- `swapai auth set <provider>` prompts with hidden input (`getpass`) and stores the key in the keychain (service `swapai`, username = provider). `keyring` API names `get_password`/`set_password`/`delete_password` are from memory: UNVERIFIED. `swapai auth clear <provider>` removes it.
- If no keychain backend works, `auth set` fails with an explanation and tells the user to use an environment variable. It does not fall back to a file.
- Never accept keys as command-line arguments (shell history, `ps`).
- Keys are held in memory in a wrapper whose repr is masked, and are never written to `.swapai/`, HANDOFF.md, TASK.md, prompts, logs, or DBs.

### Redaction
- Logs: central filter masks (a) exact values of every loaded secret and (b) provider key patterns (patterns UNVERIFIED, source from provider docs).
- Stored content: redact-at-write for everything persisted, including message content, tool output, and `approvals.args_json` (ADR-0002). Same masking functions as logs.
- Input-side key detection: before storing or sending a user message, scan for key-like strings (provider patterns plus generic high-entropy token heuristics, both UNVERIFIED/tunable). If found, mask them before storage and warn the user ("a key-like string was masked in history"). The unmasked text is still sent to the current backend only if the user confirms in interactive mode. In `swapai run`, the message is sent masked-in-storage only, with a warning on stderr. Detection is best-effort and will miss some secrets.
- Tool output (API-backend `run_command`, `read_file`) is scrubbed before storage and before being passed to any other provider.

### Environment passed to children
- CLI children and `run_command` get an allow-listed environment, not the full parent environment, and never other providers' API keys. Per-backend allow-lists are UNVERIFIED: each CLI's required variables (HOME, PATH, proxy, config dirs, its own auth variables) must be determined in Phase 2/5. Over-scrubbing may break a CLI's own login (for example if it needs a variable we dropped), so the allow-list is configurable and `doctor` reports missing-variable symptoms.
- A static test checks the codebase never references `~/.claude`, `~/.codex`, `~/.gemini` credential files.

### One account per provider
Defined as one config entry per provider ID, enforced by the config schema. SwapAI does not read credentials to verify account identity. Edge case: a user may legitimately use Claude Code CLI (subscription login) and an Anthropic API key (separate API account) if an Anthropic API backend is ever added. These are two different products/accounts and SwapAI cannot tell if they belong to the same person. This is the user's responsibility under each provider's terms and is documented, not detected.

## Consequences
- Headless users must use environment variables, which can leak via process listings of their own shell setup. Documented.
- Test matrix: keyring backend present/absent on three OSes.
- `/status` shows only "key present: yes/no (source: env|keychain)".
