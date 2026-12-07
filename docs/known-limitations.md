# Known Limitations and Unverified Items

Last updated: Phase 1. Dev machine is Linux. Anything not listed as VERIFIED is UNVERIFIED and must be confirmed in Phase 2 with a recorded sample or `--help` output. Items move to VERIFIED only with evidence (date, tool version, captured output).

## 1. Verified-negative facts (design around them)

| # | Fact | Source | Consequence |
|---|------|--------|-------------|
| V1 | Gemini CLI 0.72 personal Google OAuth login is blocked by Google ("client no longer supported for Gemini Code Assist for individuals"), exit 1 | Phase 0 | Gemini is an API backend by default (ADR-0008) |
| V2 | Gemini CLI headless in an untrusted dir exits 55. `--skip-trust` exists (VERIFIED in help). The env var `GEMINI_CLI_TRUST_WORKSPACE=true` is documented in the CLI error message, behavior not tested | Phase 0 | Single trust gate (ADR-0008), flag passed only after explicit per-project consent |
| V3 | Gemini CLI with no auth gives JSON error code 41, exit 41 | Phase 0 | Maps to `AuthError` |
| V4 | Codex "model not supported with ChatGPT account" arrives as JSONL `error`/`turn.failed` events | Phase 0 | Classify as config/`BackendError`, never as limit (ADR-0004) |
| V5 | Claude Code `-p` skips the workspace trust dialog (VERIFIED from help text) | Phase 0 | SwapAI's own trust gate is the only gate for Claude (ADR-0008) |

## 2. Verified-positive facts relied on

| Fact | Tool/version |
|------|--------------|
| `claude -p ... --output-format json` returns one JSON object (session_id, usage, total_cost_usd, terminal_reason, modelUsage); `--output-format stream-json`, `--include-partial-messages`, `--resume`, `-c`, `--permission-mode` (choices incl. acceptEdits, auto, bypassPermissions, manual; help list truncated, so the full list is UNVERIFIED), `--allowedTools`, `--disallowedTools`, `--add-dir` exist | claude 2.1.337 |
| `codex exec [PROMPT]`, stdin prompt (help text), `--json` event names thread.started, turn.started, item.completed, error, turn.failed (full event schema UNVERIFIED), `-s`, `-C`, `-o`, `--skip-git-repo-check`, `--ephemeral`, `exec resume` | codex-cli 0.166.0 |
| Gemini `-p`, `-o text|json|stream-json`, `--approval-mode default|auto_edit|yolo|plan`, `-r`, `--include-directories`, `--skip-trust` | gemini 0.72.0 |
| Gemini API base `https://generativelanguage.googleapis.com/v1beta`, header `x-goog-api-key`, models list works (e.g. gemini-2.5-flash) | Phase 0 |
| Tooling: uv 0.13.8, git 2.53.0, node 26.13.1, Python 3.12.16 and 3.14.4 | dev machine |

### 2.1 API provider facts verified in Phase 4 (real calls, 2026-12-07)

| Fact | Provider |
|------|----------|
| OpenAI-compatible chat endpoint `POST https://generativelanguage.googleapis.com/v1beta/openai/chat/completions` with `Authorization: Bearer <key>` works. Model `gemini-3.5-flash-lite` answers; `usage` has `prompt_tokens`/`completion_tokens`/`total_tokens` | Gemini API |
| Streaming (`stream:true`, `stream_options.include_usage:true`) sends SSE `data:` lines with `choices[0].delta.content`, a cumulative `usage` object in every chunk, `finish_reason` on the last content chunk, then `data: [DONE]` | Gemini API |
| Tool calling returns `choices[0].message.tool_calls[]` with `id`, `function.name`, `function.arguments` (a JSON string) and `finish_reason: "tool_calls"` | Gemini API |
| Gemini 3 responses add `extra_content.google.thought_signature` to messages and tool calls. Whether it must be echoed back in multi-turn tool use is UNVERIFIED, so the adapter preserves it | Gemini API |
| Error bodies are a JSON **array**: `[{"error":{"code","message","status"}}]` | Gemini API |
| A retired model returns HTTP 404 `NOT_FOUND` ("no longer available to new users"; `gemini-2.5-flash` hit this). This is a config error, not a limit | Gemini API |
| An invalid key returns HTTP **400** `INVALID_ARGUMENT` "Please pass a valid API key" (not 401), so auth classification must look at the message too | Gemini API |
| `GET https://api.groq.com/openai/v1/models` without a key returns HTTP 401 `{"error":{"message":"Invalid API Key","type":"invalid_request_error","code":"invalid_api_key"}}` | Groq |
| `GET https://openrouter.ai/api/v1/models` is public (HTTP 200) | OpenRouter |

Still UNVERIFIED for API backends: 429 body/headers/`Retry-After` for every provider (no limit was triggered), Groq and OpenRouter success/streaming/tool-call shapes (no keys used), streaming of tool-call fragments for any provider, and whether free-tier requests are used for training (read each provider's terms).

## 3. UNVERIFIED items

### Limit and failure behavior (highest risk)
| ID | Item | Needed to verify | Blocks |
|----|------|------------------|--------|
| U1 | Claude Code usage-limit output (exit code, text, JSON fields, `terminal_reason` value, reset time format) | Capture real limit event | `limits.yaml` claude rules |
| U2 | Codex CLI usage-limit output | Same | codex rules |
| U3 | Gemini CLI limit output and success output | Same, API-key auth | gemini-cli rules |
| U4 | Gemini API 429 body and headers (Retry-After?) | Trigger or read docs | gemini-api rules |
| U5 | Groq and OpenRouter 429 behavior, rate-limit headers, free-tier limits | Docs + live test | API rules |
| U6 | Success output formats: Codex `--json` full event schema, Gemini json/stream-json, Claude stream-json event schema | Run real tasks | parsers (ADR-0007) |

### Backends and APIs
| ID | Item |
|----|------|
| U7 | Gemini API generateContent, streaming, function/tool calling, and OpenAI-compat endpoint behavior |
| U8 | Groq and OpenRouter: base URLs, OpenAI-compat conformance, tool-calling support per model |
| U9 | Whether Claude `-p` accepts the prompt on stdin |
| U10 | Which permission-mode/sandbox/approval values allow unattended edits without full bypass, per CLI |
| U11 | Whether resuming a CLI-native session (`--resume`, `exec resume`) after other backends edited files is useful or harmful |
| U12 | Gemini CLI API-key auth path in 0.72 and its headless behavior |
| U13 | Whether CLIs honor `NO_COLOR` or other non-interactive env hints |

### Libraries and tooling (ADR-0001/0005/0006)
| ID | Item |
|----|------|
| U14 | Current versions, licences, and Python 3.11-3.14 wheel availability of typer, pydantic, httpx, platformdirs, keyring, prompt_toolkit, rich, PyYAML or ruamel.yaml, TOML writer |
| U15 | Exact function names and per-OS paths of platformdirs; keyring API names and failure behavior with no backend (headless Linux) |
| U16 | pydantic v2 + mypy strict plugin compatibility |
| U17 | Whether rich honors `NO_COLOR`; prompt_toolkit + rich interplay on Windows consoles |
| U18 | Packaging backend choice (hatchling vs setuptools) |

### Git and platform
| ID | Item |
|----|------|
| U19 | Plumbing recipe for hidden-ref checkpoints (`GIT_INDEX_FILE`, `write-tree`, `commit-tree`, `update-ref`) incl. untracked files, submodules, and `git stash create` untracked behavior on git 2.53 |
| U20 | `git status --porcelain` format flags and rebase/merge-in-progress detection |
| U21 | All Windows behavior: `.cmd` shim launching and quoting, Job Object tree kill vs `taskkill /T`, CTRL_BREAK delivery, command-line length, console encoding, file ACLs for `.swapai/` |
| U22 | All macOS behavior (Keychain prompts, process-group kill, paths) |
| U23 | SQLite WAL behavior on network or synced folders (assumed unsupported) |

## 4. Design limitations accepted

- Failover to CLIs is conservative until real limit samples are collected: unverified rules only ask the user (ADR-0004).
- CLI backends cannot receive provider-agnostic message history. They get context from the working tree, git, and HANDOFF.md only, so conversational nuance can be lost on handoff.
- Handoff quality depends on SwapAI-generated summaries, because the limited backend cannot be asked to write one.
- Only one account per provider (by design). Users with several accounts must choose one.
- Gemini API is the supported path; Gemini CLI is experimental, off by default, API-key auth only, personal-OAuth blocked (V1). The API free tier may train on user data.
- Non-git projects get degraded checkpointing (ADR-0003).
- Windows support is best-effort until U21 is resolved.
- v1 has no unattended CLI failover until real limit samples are captured (ask-first). In non-TTY `swapai run`, an unverified limit match fails with a distinct exit code.
- API-only fallback in non-TTY `swapai run` cannot write or run commands (approval-gated), so tasks needing them fail with a clear exit code.
- CLI backends run at `edit-restricted` only. If a CLI cannot edit headlessly at that level, the run fails (no bypass/yolo/danger-full-access, ever). Exact flag values are UNVERIFIED until Phase 5.
- No-git projects: no checkpoint (HANDOFF.md only), no rollback.
- Per-backend environment allow-lists are UNVERIFIED (Phase 2/5). Over-scrubbing may break a CLI's own login.
- Input-side key detection is best-effort. Secrets can still end up in stored history.
- Snapshot sensitive-path deny list is heuristic.
- `.swapai/` contents are untrusted (writable by CLI children). Trust and cooldowns live in the global DB.
