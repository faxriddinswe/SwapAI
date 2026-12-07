"""Project DB schema and ordered migrations (ADR-0002). Append-only."""

from __future__ import annotations

_V1: tuple[str, ...] = (
    """CREATE TABLE sessions (
  id INTEGER PRIMARY KEY, created_at INTEGER NOT NULL,
  title TEXT, goal TEXT, active_backend TEXT,
  mode TEXT NOT NULL DEFAULT 'auto' CHECK(mode IN ('auto','pinned'))
)""",
    """CREATE TABLE messages (
  id INTEGER PRIMARY KEY,
  session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
  seq INTEGER NOT NULL,
  role TEXT NOT NULL CHECK(role IN ('user','assistant','system','tool')),
  content TEXT NOT NULL, meta_json TEXT, created_at INTEGER NOT NULL,
  UNIQUE(session_id, seq)
)""",
    """CREATE TABLE summaries (
  id INTEGER PRIMARY KEY,
  session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
  upto_seq INTEGER NOT NULL, content TEXT NOT NULL, created_at INTEGER NOT NULL
)""",
    """CREATE TABLE runs (
  id INTEGER PRIMARY KEY,
  session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
  backend TEXT NOT NULL, started_at INTEGER NOT NULL, ended_at INTEGER,
  outcome TEXT, error_class TEXT, usage_json TEXT, native_session_id TEXT
)""",
    """CREATE TABLE handoffs (
  id INTEGER PRIMARY KEY,
  session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
  from_backend TEXT, to_backend TEXT, created_at INTEGER NOT NULL,
  checkpoint_ref TEXT, git_head TEXT, dirty INTEGER, handoff_md_sha TEXT
)""",
    """CREATE TABLE approvals (
  id INTEGER PRIMARY KEY,
  run_id INTEGER REFERENCES runs(id) ON DELETE CASCADE,
  tool TEXT NOT NULL, args_json TEXT, decision TEXT NOT NULL, created_at INTEGER NOT NULL
)""",
)

# Ordered migrations (each a tuple of single statements); user_version == number applied.
# Append only. Statements are never split at runtime.
MIGRATIONS: tuple[tuple[str, ...], ...] = (_V1,)
