"""Per-project SQLite session store (ADR-0002, FR-30).

Everything textual is redacted before INSERT. SQL is parameterized only.
"""

from __future__ import annotations

import contextlib
import json
import os
import random
import sqlite3
import stat
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from types import TracebackType

from swapai.backends.base import Message, Usage
from swapai.core.errors import SwapAIError
from swapai.core.session_schema import MIGRATIONS
from swapai.security.redact import Redactor

Clock = Callable[[], float]
_OPEN_BUDGET_SECONDS = 5.0
_CORRUPT_MARKERS = ("not a database", "malformed", "corrupt", "encrypted")


class SessionStoreError(SwapAIError):
    """The session database cannot be used (for example it is from a newer SwapAI)."""


@dataclass(frozen=True)
class SessionInfo:
    id: int
    created_at: int
    title: str | None
    goal: str | None
    active_backend: str | None
    mode: str


class SessionStore:
    def __init__(
        self,
        db_path: Path,
        redactor: Redactor,
        *,
        clock: Clock = time.time,
        migrations: tuple[tuple[str, ...], ...] = MIGRATIONS,
    ) -> None:
        self._redactor = redactor
        self._clock = clock
        self._path = db_path
        _prepare_db_file(db_path)
        # Connections are single-thread (sqlite3 check_same_thread default): each thread
        # must open its own SessionStore. Cross-thread use raises ProgrammingError.
        deadline = time.monotonic() + _OPEN_BUDGET_SECONDS
        while True:
            try:
                self._conn = self._open(migrations)
                break
            except sqlite3.OperationalError as exc:
                if not _is_busy(exc):
                    raise _open_error(db_path, exc) from None
                if time.monotonic() >= deadline:
                    raise SessionStoreError(
                        f"The session database {db_path} is busy; another SwapAI process is "
                        "using it. Try again in a moment."
                    ) from None
                time.sleep(random.uniform(0.01, 0.1))  # noqa: S311  # nosec B311 - retry jitter, not crypto
            except sqlite3.DatabaseError as exc:
                raise _open_error(db_path, exc) from None
        self._chmod()

    def _open(self, migrations: tuple[tuple[str, ...], ...]) -> sqlite3.Connection:
        conn = sqlite3.connect(self._path, isolation_level=None)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=1000")
            conn.execute("PRAGMA trusted_schema=OFF")
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            self._migrate(conn, migrations)
            conn.execute("PRAGMA busy_timeout=5000")
        except BaseException:
            conn.close()
            raise
        return conn

    # -- lifecycle ---------------------------------------------------------
    def _migrate(self, conn: sqlite3.Connection, migrations: tuple[tuple[str, ...], ...]) -> None:
        conn.execute("BEGIN IMMEDIATE")
        try:
            # Read the version inside the write lock so concurrent openers cannot race.
            current = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if current > len(migrations):
                raise SessionStoreError(
                    f"{self._path} has schema version {current}, newer than this SwapAI "
                    f"supports ({len(migrations)}). Upgrade SwapAI or use a different "
                    "project folder."
                )
            for version in range(current, len(migrations)):
                for stmt in migrations[version]:
                    conn.execute(stmt)
                conn.execute(f"PRAGMA user_version={version + 1}")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")

    def _chmod(self) -> None:
        if os.name != "posix":
            return  # Windows ACL behaviour UNVERIFIED
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(self._path) + suffix)
            if p.exists():
                p.chmod(0o600)

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> SessionStore:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    # -- helpers -----------------------------------------------------------
    def _now(self) -> int:
        return int(self._clock())

    def _r(self, text: str | None) -> str | None:
        return None if text is None else self._redactor.redact(text)

    def _json(self, obj: object) -> str:
        dumped = self._redactor.redact(
            json.dumps(self._redactor.redact_obj(obj), ensure_ascii=False, default=str)
        )
        try:
            json.loads(dumped)
        except ValueError:  # masking broke the JSON: fail closed
            return json.dumps({"redacted": True})
        return dumped

    # -- sessions ----------------------------------------------------------
    def create_session(self, title: str | None = None, goal: str | None = None) -> int:
        cur = self._conn.execute(
            "INSERT INTO sessions(created_at, title, goal) VALUES (?,?,?)",
            (self._now(), self._r(title), self._r(goal)),
        )
        self._chmod()
        return _rowid(cur)

    def get_session(self, session_id: int) -> SessionInfo | None:
        row = self._conn.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
        return None if row is None else _info(row)

    def latest_session(self) -> SessionInfo | None:
        row = self._conn.execute("SELECT * FROM sessions ORDER BY id DESC LIMIT 1").fetchone()
        return None if row is None else _info(row)

    def set_active_backend(self, session_id: int, backend: str | None) -> None:
        self._conn.execute(
            "UPDATE sessions SET active_backend=? WHERE id=?", (self._r(backend), session_id)
        )

    def set_mode(self, session_id: int, mode: str) -> None:
        self._conn.execute("UPDATE sessions SET mode=? WHERE id=?", (mode, session_id))

    # -- messages ----------------------------------------------------------
    def add_message(
        self,
        session_id: int,
        role: str,
        content: str,
        meta: Mapping[str, object] | None = None,
    ) -> int:
        meta_json = self._json(dict(meta)) if meta else None
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            row = self._conn.execute(
                "SELECT COALESCE(MAX(seq), 0) + 1 FROM messages WHERE session_id=?", (session_id,)
            ).fetchone()
            seq = int(row[0])
            self._conn.execute(
                "INSERT INTO messages(session_id, seq, role, content, meta_json, created_at) "
                "VALUES (?,?,?,?,?,?)",
                (session_id, seq, role, self._r(content), meta_json, self._now()),
            )
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise
        self._conn.execute("COMMIT")
        return seq

    def messages(self, session_id: int, limit: int | None = None) -> list[Message]:
        """Messages in seq order. With ``limit``, the most recent ``limit`` (still ordered)."""
        if limit is None:
            rows = self._conn.execute(
                "SELECT role, content, meta_json FROM messages WHERE session_id=? ORDER BY seq",
                (session_id,),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT role, content, meta_json FROM ("
                "SELECT seq, role, content, meta_json FROM messages WHERE session_id=? "
                "ORDER BY seq DESC LIMIT ?) ORDER BY seq",
                (session_id, max(limit, 0)),
            ).fetchall()
        return [
            Message(
                role=r["role"],
                content=r["content"],
                meta=json.loads(r["meta_json"]) if r["meta_json"] else {},
            )
            for r in rows
        ]

    def add_summary(self, session_id: int, upto_seq: int, content: str) -> int:
        cur = self._conn.execute(
            "INSERT INTO summaries(session_id, upto_seq, content, created_at) VALUES (?,?,?,?)",
            (session_id, upto_seq, self._r(content), self._now()),
        )
        return _rowid(cur)

    def latest_summary(self, session_id: int) -> tuple[int, str] | None:
        row = self._conn.execute(
            "SELECT upto_seq, content FROM summaries WHERE session_id=? ORDER BY id DESC LIMIT 1",
            (session_id,),
        ).fetchone()
        return None if row is None else (int(row["upto_seq"]), str(row["content"]))

    # -- runs, handoffs, approvals ----------------------------------------
    def record_run(
        self,
        session_id: int,
        backend: str,
        started_at: float,
        ended_at: float | None,
        outcome: str | None,
        error_class: str | None = None,
        usage: Usage | None = None,
        native_session_id: str | None = None,
    ) -> int:
        cur = self._conn.execute(
            "INSERT INTO runs(session_id, backend, started_at, ended_at, outcome, error_class, "
            "usage_json, native_session_id) VALUES (?,?,?,?,?,?,?,?)",
            (
                session_id,
                self._r(backend),
                int(started_at),
                None if ended_at is None else int(ended_at),
                self._r(outcome),
                self._r(error_class),
                None if usage is None else self._json(asdict(usage)),
                self._r(native_session_id),
            ),
        )
        return _rowid(cur)

    def record_handoff(
        self,
        session_id: int,
        from_backend: str | None,
        to_backend: str | None,
        checkpoint_ref: str | None = None,
        git_head: str | None = None,
        dirty: bool | None = None,
        handoff_md_sha: str | None = None,
    ) -> int:
        cur = self._conn.execute(
            "INSERT INTO handoffs(session_id, from_backend, to_backend, created_at, "
            "checkpoint_ref, git_head, dirty, handoff_md_sha) VALUES (?,?,?,?,?,?,?,?)",
            (
                session_id,
                self._r(from_backend),
                self._r(to_backend),
                self._now(),
                self._r(checkpoint_ref),
                self._r(git_head),
                None if dirty is None else int(dirty),
                self._r(handoff_md_sha),
            ),
        )
        return _rowid(cur)

    def record_approval(
        self,
        run_id: int | None,
        tool: str,
        args: Mapping[str, object] | None,
        decision: str,
    ) -> int:
        cur = self._conn.execute(
            "INSERT INTO approvals(run_id, tool, args_json, decision, created_at) "
            "VALUES (?,?,?,?,?)",
            (
                run_id,
                self._r(tool),
                None if args is None else self._json(dict(args)),
                self._r(decision),
                self._now(),
            ),
        )
        return _rowid(cur)

    # -- deletion ----------------------------------------------------------
    def clear_session(self, session_id: int, purge: bool = False) -> None:
        """Delete messages and summaries; with ``purge`` delete the whole session."""
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            self._conn.execute("DELETE FROM messages WHERE session_id=?", (session_id,))
            self._conn.execute("DELETE FROM summaries WHERE session_id=?", (session_id,))
            if purge:
                self._conn.execute(
                    "DELETE FROM approvals WHERE run_id IN "
                    "(SELECT id FROM runs WHERE session_id=?)",
                    (session_id,),
                )
                self._conn.execute("DELETE FROM runs WHERE session_id=?", (session_id,))
                self._conn.execute("DELETE FROM handoffs WHERE session_id=?", (session_id,))
                self._conn.execute("DELETE FROM sessions WHERE id=?", (session_id,))
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise
        self._conn.execute("COMMIT")
        if purge:
            self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            self._conn.execute("VACUUM")


def _info(row: sqlite3.Row) -> SessionInfo:
    return SessionInfo(
        id=row["id"],
        created_at=row["created_at"],
        title=row["title"],
        goal=row["goal"],
        active_backend=row["active_backend"],
        mode=row["mode"],
    )


def _is_busy(exc: sqlite3.DatabaseError) -> bool:
    text = str(exc).lower()
    return "locked" in text or "busy" in text


def _open_error(path: Path, exc: sqlite3.DatabaseError) -> SessionStoreError:
    text = str(exc).lower()
    if any(marker in text for marker in _CORRUPT_MARKERS):
        return SessionStoreError(
            f"Cannot open session database {path} ({type(exc).__name__}). It may be corrupt or "
            "not a SwapAI database. Move it aside (or run /clear --purge) to start fresh."
        )
    return SessionStoreError(
        f"Cannot open session database {path} ({type(exc).__name__}). Check file permissions "
        "and disk space."
    )


def _prepare_db_file(path: Path) -> None:
    """Refuse symlinks and create the file 0600 before sqlite opens it (no umask window)."""
    if path.parent.is_symlink():
        raise SessionStoreError(f"{path.parent} is a symlink; refusing to use it.")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    with contextlib.suppress(FileExistsError):
        os.close(os.open(path, flags, 0o600))
    st = path.lstat()
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise SessionStoreError(f"{path} is a symlink or not a regular file; refusing to use it.")
    if sys.platform != "win32":
        if st.st_uid != os.getuid():
            raise SessionStoreError(f"{path} is not owned by the current user; refusing it.")
        path.chmod(0o600)


def _rowid(cur: sqlite3.Cursor) -> int:
    if cur.lastrowid is None:  # pragma: no cover - INSERT always sets it
        raise SessionStoreError("insert did not return a row id")
    return cur.lastrowid
