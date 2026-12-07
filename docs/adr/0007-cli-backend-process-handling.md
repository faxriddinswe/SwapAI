# ADR-0007: CLI-backend process handling

Status: Proposed

## Context
CLI backends (Claude Code, Codex CLI, Gemini CLI) run as non-interactive subprocesses with cwd = project root. SwapAI must stream their output, cancel them reliably (including grandchildren such as shells and test runners they spawn), and behave on Windows, macOS, and Linux. Windows and macOS behavior is UNVERIFIED (dev machine is Linux).

Verified invocation facts (Phase 0, claude 2.1.337, codex-cli 0.166.0, gemini 0.72.0):
- Claude: `claude -p "<prompt>" --output-format json` returns ONE JSON object (session_id, usage, total_cost_usd, terminal_reason, modelUsage). `--output-format stream-json` and `--include-partial-messages` are VERIFIED. Permission flags: `--permission-mode` (choices incl. acceptEdits, auto, bypassPermissions, manual; help list was truncated so the full list is UNVERIFIED), `--allowedTools`, `--disallowedTools`, `--add-dir`. VERIFIED from help text: `-p` skips the workspace trust dialog.
- Codex: `codex exec [PROMPT]` (stdin prompt supported per help text: VERIFIED), `--json` JSONL events thread.started, turn.started, item.completed, error, turn.failed (VERIFIED names; full schema UNVERIFIED), `-s`, `-C`, `-o FILE`, `--skip-git-repo-check`, `--ephemeral`, `exec resume`.
- Gemini: `-p`, `-o text|json|stream-json`, `--approval-mode`, `--skip-trust`, exit 55 for untrusted dir, exit 41 for no auth.

## Decisions

### Spawning
- Use `asyncio.create_subprocess_exec` (argv list, never `shell=True`). Prompts go via stdin where the CLI supports it (Codex: verified) or as an argv element otherwise. Very long prompts as argv are limited by OS (Windows about 32k chars command line: UNVERIFIED), so for Claude and Gemini prefer a short prompt that says "read .swapai/TASK.md" (task text written to a file under `.swapai/`) when the task exceeds a threshold. Whether Claude `-p` reads stdin is UNVERIFIED.
- Resolve the executable with `shutil.which` once, store the absolute path, and show it in `doctor`.
- Environment: minimal allow-listed env (ADR-0005). Force `NO_COLOR` and non-interactive hints. Whether each CLI honors them is UNVERIFIED.
- `stdin` is closed or `DEVNULL` unless a prompt is piped, so a CLI cannot hang waiting for input. A watchdog applies an idle timeout (no output for N s, configurable) and an overall timeout.

### Windows .cmd/.ps1 shims
- npm-installed CLIs on Windows are commonly `.cmd` shims. Launching `.cmd` through `CreateProcess` without a shell is problematic, and the safe approach (resolve with `shutil.which`, which honors PATHEXT, then run via `cmd.exe /c` with strict argument quoting, or resolve the underlying `node` + script) is UNVERIFIED. Quoting bugs here are an injection risk (the prompt is user-controlled).
- Mitigation: on Windows, never put the prompt in argv for shim-launched CLIs. Send it via stdin or a file where the CLI allows, and add a test with metacharacters (`& | ^ % " <`). If a CLI offers neither, document it as a known limitation and have it use the file-based approach.
- Decision on the exact mechanism deferred to a Phase 2 spike on a real Windows machine.

### Process-tree kill
- POSIX (Linux/macOS): start the child in a new session (`start_new_session=True`, API existence standard in subprocess) so it is its own process group, then `os.killpg(pgid, SIGTERM)`, wait a grace period (target 3 s), then `SIGKILL`.
- Windows: start with `creationflags=CREATE_NEW_PROCESS_GROUP`. Tree kill via `taskkill /PID <pid> /T /F` (a system tool, behavior UNVERIFIED on our target versions), or a Job Object with `KILL_ON_JOB_CLOSE` (needs `pywin32` or `ctypes`, more robust, more code). Recommended: Job Object via ctypes, `taskkill /T` as fallback. UNVERIFIED, spike required.
- A cancel token triggers: graceful interrupt (SIGINT/CTRL_BREAK_EVENT) -> terminate -> kill, and then confirms no children remain (psutil is an optional dependency, UNVERIFIED need).
- Cleanup also runs on SwapAI exit, via `atexit` and signal handlers, so no orphans survive a crash where possible.

### Streaming parse
- Prefer structured output: Claude `stream-json`, Codex `--json`, Gemini `-o stream-json`. Event schemas other than those listed in Phase 0 are UNVERIFIED. Parsers are tolerant: unknown event types are logged and skipped, not fatal.
- Read stdout line by line (NDJSON) with a bounded buffer and a maximum line size. Read stderr concurrently into a ring buffer to avoid pipe-fill deadlock.
- Map events to `Result` chunks (text, tool activity, usage, final). Classification (limit/auth/transient/config) goes through `limits.yaml` (ADR-0004). Parsers only normalize.
- Fallback when the structured stream is unavailable or breaks: plain text mode with no usage data.
- Final result source: for Codex, `-o FILE` (verified flag) gives the last message robustly. For Claude, the terminal JSON result.
- Claude's `terminal_reason` is a verified field, but its values on a limit are UNVERIFIED.

### Permissions passed to CLIs
- Uses the single enum `read-only | ask | edit-restricted` defined in ADR-0008, mapped per backend (Claude `--permission-mode` such as acceptEdits, Codex `-s` workspace-write, Gemini `--approval-mode` such as auto_edit). Exact values and headless behavior are UNVERIFIED until Phase 5. `bypassPermissions`, `yolo`, `danger-full-access` are never used and not offered as an opt-in. If a CLI cannot edit headlessly at `edit-restricted`, the run fails with a clear error, with no escalation.
- The trust gate (ADR-0008) must pass before any CLI is spawned.
- Terminal output from children is stripped of escape sequences (except SwapAI's own styling) before display and storage (FR-71).
- Per-backend environment allow-lists are UNVERIFIED and must be determined in Phase 2/5. Over-scrubbing may break a CLI's own login or proxy settings (ADR-0005).

## Consequences
- Windows support carries the most risk and is staged as best-effort until the spike.
- A fake-CLI test harness (scripted Python scripts emitting canned streams, exit codes, and spawning grandchildren) is needed to test kill logic on all OSes in CI.
