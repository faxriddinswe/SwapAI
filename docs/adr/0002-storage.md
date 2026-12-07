# ADR-0002: Storage (SQLite)

Status: Proposed

## Context
We need durable, per-project session history, cooldowns that survive restarts, usage counters, and handoff records. Data must survive crashes and be inspectable. User-level settings are separate (ADR-0001, ADR-0005).

## Options
- A. SQLite per project at `<project>/.swapai/swapai.db` (stdlib `sqlite3`).
- B. JSON/JSONL files per project. Simple, but concurrent writes and querying are weak.
- C. One global SQLite DB in the user data dir, keyed by project path. Cooldowns are global, which is correct (limits belong to the account, not the project), but history leaks across projects and moving a project loses its history.
- D. Hybrid: per-project DB for sessions/handoffs, plus a small global DB (or file) for provider cooldowns.

## Decision
Option D. Rationale: a usage limit is a property of the provider account, so a cooldown set in project X must also apply in project Y. Session history is per project and should travel with `.swapai/`.

- Project DB: `<project>/.swapai/swapai.db` (sessions, messages, handoffs, runs, tool approvals).
- Global DB: `<user_data_dir>/swapai/state.db` (cooldowns, failure counters, `limits` observations).
- Pragmas: `journal_mode=WAL`, `foreign_keys=ON`, `busy_timeout` set. WAL on network filesystems is UNVERIFIED and is documented as unsupported.
- Schema versioning via `PRAGMA user_version` plus ordered migration scripts.
- Timestamps are UTC ISO-8601 text or integer epoch seconds (pick one in Phase 2; sketch uses epoch).

## Schema sketch (not final)

```sql
-- project DB
CREATE TABLE sessions (
  id INTEGER PRIMARY KEY, created_at INTEGER NOT NULL,
  title TEXT, goal TEXT, active_backend TEXT, mode TEXT  -- 'auto'|'pinned'
);
CREATE TABLE messages (
  id INTEGER PRIMARY KEY, session_id INTEGER NOT NULL REFERENCES sessions(id),
  seq INTEGER NOT NULL, role TEXT NOT NULL CHECK(role IN ('user','assistant','system','tool')),
  content TEXT NOT NULL, meta_json TEXT,      -- backend, model, tokens, tool name, redaction flags
  created_at INTEGER NOT NULL, UNIQUE(session_id, seq)
);
CREATE TABLE summaries (                       -- rolling summary for API backends
  session_id INTEGER, upto_seq INTEGER, content TEXT, created_at INTEGER
);
CREATE TABLE runs (                            -- one backend attempt
  id INTEGER PRIMARY KEY, session_id INTEGER, backend TEXT, started_at INTEGER,
  ended_at INTEGER, outcome TEXT,              -- ok|limit|auth|transient|error|cancelled
  error_class TEXT, usage_json TEXT, native_session_id TEXT  -- e.g. CLI resume id (UNVERIFIED reuse)
);
CREATE TABLE handoffs (
  id INTEGER PRIMARY KEY, session_id INTEGER, from_backend TEXT, to_backend TEXT,
  created_at INTEGER, checkpoint_ref TEXT, git_head TEXT, dirty INTEGER, handoff_md_sha TEXT
);
CREATE TABLE approvals (
  id INTEGER PRIMARY KEY, run_id INTEGER, tool TEXT, args_json TEXT, decision TEXT, created_at INTEGER
);

-- global DB
CREATE TABLE cooldowns (
  backend TEXT PRIMARY KEY, until INTEGER NOT NULL, reason TEXT, source TEXT  -- 'reset_at'|'default'
);
CREATE TABLE failures (backend TEXT, at INTEGER, kind TEXT);  -- rolling window for sort
CREATE TABLE limit_observations (backend TEXT, at INTEGER, raw_redacted TEXT, rule_id TEXT);
```

## Consequences
- Two stores add a small complexity, but semantics are correct.
- `native_session_id` lets the router resume a CLI's own session (Claude `--resume` verified, Codex `exec resume` verified) when returning to a backend, but whether resumed context is still valid after other backends edited files is UNVERIFIED. Default is a fresh run plus HANDOFF.md.
- Redact-at-write: all stored content (messages, tool output, `approvals.args_json`, `limit_observations`, summaries) passes through the central redactor (ADR-0005) before insertion. Loaded secret values and provider key patterns are masked. User-pasted keys are detected on input and masked before storage, with a warning. Detection is best-effort, so the DB may still contain undetected secrets. The DB therefore lives in a gitignored folder with user-only permissions where the OS supports it (chmod 700/600; Windows ACL behavior UNVERIFIED). `/clear --purge` deletes history.
- Authority: the project DB and everything in `<project>/.swapai/` is writable by a CLI child and so is untrusted for security decisions. Trust grants (ADR-0008) and cooldowns are authoritative only in the global DB, which lives in the user data dir outside any project.
- Added to the global DB: `CREATE TABLE trust (project_realpath TEXT, subject TEXT, level TEXT, identity_hash TEXT, granted_at INTEGER, PRIMARY KEY(project_realpath, subject));`. `level` is the permission enum from ADR-0008.

## Phase 3 implementation notes
- `.swapai/`, `.swapai/logs` and the DB file are refused if they are symlinks (even inside the root); ownership is checked with `lstat` on POSIX. DB files are created 0600 with `O_EXCL|O_NOFOLLOW` before sqlite connects (Windows behaviour UNVERIFIED).
- Migrations run inside `BEGIN IMMEDIATE` and re-read `user_version` inside the transaction, so concurrent first opens are safe. A DB with a newer `user_version`, a corrupt file, or a non-SQLite file raises a friendly `SessionStoreError` / `CooldownStoreError`. `PRAGMA trusted_schema=OFF` is set because a repo-supplied DB is untrusted.
- `SessionStore` connections are single-threaded (`check_same_thread` default). Callers needing threads must serialise access.
- Cooldown `until` is clamped to now + 30 days; non-finite values fall back to the default cooldown.
