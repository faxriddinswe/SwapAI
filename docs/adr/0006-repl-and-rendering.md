# ADR-0006: REPL library and rendering

Status: Proposed

## Context
The REPL needs line editing, history, slash-command completion, multi-line input, and clean cancellation (Ctrl+C) while a backend streams output. It must work on Windows Terminal, legacy conhost, macOS Terminal, and common Linux terminals, and degrade when stdin/stdout are not TTYs (`swapai run` in pipes/CI).

All library capability claims here are UNVERIFIED and must be confirmed in Phase 2.

## Options
- A. `readline` (stdlib). Absent on Windows (needs pyreadline3, which is third-party), weak multi-line, no async. Rejected.
- B. `input()` only. Zero deps, no history or completion on some platforms. Fallback mode only.
- C. `prompt_toolkit`: cross-platform including Windows, completion, history, multi-line, key bindings, asyncio integration, `patch_stdout` to print while the prompt is active. Larger dependency. Known to be mature, but the Windows console behavior with each terminal is UNVERIFIED.
- D. Full TUI (textual). Overkill and harder to test, heavier.
- E. `cmd2`/`click-repl`. Less control over streaming/async.

Rendering:
- `rich` for markdown, syntax highlighting, panels, tables (`/usage`, `/backends`), and live/status spinners. Alternative: plain ANSI. Rich is also commonly pulled in by typer (UNVERIFIED), so cost is probably low.

## Decision
prompt_toolkit for input (history file under the user data dir, slash-command completer, Ctrl+C handling) plus rich for output. Confirm as open decision 3.

Design rules:
- UI is a thin layer behind a `Renderer`/`InputSource` protocol so core is testable without a terminal and so `swapai run` can use a plain renderer.
- Detect non-TTY or `NO_COLOR` and fall back to plain text with no spinners. (`NO_COLOR` is a widely used convention: UNVERIFIED that rich honors it, check.)
- Stream chunks are rendered incrementally as plain text. Markdown rendering is applied to the final message, not to partial chunks, to avoid flicker and broken fences.
- Approval prompts (tools, trust) use the same input abstraction and are never auto-answered.
- Unicode/emoji not required. ASCII fallback for legacy Windows consoles.
- Ctrl+C: first press cancels the current run (cancel token, ADR-0007). A second press within a short window exits. Ctrl+D or `/exit` exits.

## Windows concerns (all UNVERIFIED until tested)
- ANSI/VT support on legacy conhost vs Windows Terminal.
- Interplay of prompt_toolkit and rich on the same console: use one rich Console wired through `patch_stdout`.
- Encoding: force UTF-8 for subprocess pipes and the DB. CLI outputs on Windows may use the ANSI code page.
- Signal handling differs: Ctrl+C delivery to child processes (ADR-0007).

## Consequences
- Two UI dependencies instead of zero. Mitigated by the fallback to `input()` if prompt_toolkit import or TTY init fails.
- CI needs a pty-based smoke test on Linux/macOS and a Windows job (best-effort).
