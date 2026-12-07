"""Persistent provider cooldowns and failure counters (ADR-0002, global DB).

A usage limit belongs to the provider account, so this store is global (user data dir),
not per project. Only short reason strings are stored, never raw backend output.
"""

from __future__ import annotations

import math
import os
import sqlite3
import sys
from collections.abc import Iterable
from pathlib import Path

import platformdirs

from swapai.core.errors import SwapAIError
from swapai.core.sqlite_util import open_with_retry

SCHEMA_VERSION = 1
_MAX_REASON = 120
_FAILURE_RETENTION_SECONDS = 24 * 3600.0
MAX_COOLDOWN_SECONDS = 30 * 24 * 3600.0


class CooldownStoreError(SwapAIError):
    """The global state DB cannot be used (corrupt, too new, or an unsafe path)."""


def default_db_path() -> Path:
    """Global state DB location: ``<user_data_dir>/swapai/state.db``."""
    return Path(platformdirs.user_data_dir("swapai")) / "state.db"


def _short(text: str, limit: int = _MAX_REASON) -> str:
    one_line = " ".join(text.split())
    return one_line[:limit]


class CooldownStore:
    """SQLite-backed cooldowns and rolling failure records."""

    def __init__(self, path: Path | None = None) -> None:
        self._path = path if path is not None else default_db_path()
        self._prepare_files()
        self._conn = open_with_retry(self._path, self._init_conn, CooldownStoreError)

    def _init_conn(self, conn: sqlite3.Connection) -> None:
        conn.execute("PRAGMA busy_timeout=2000")
        conn.execute("PRAGMA trusted_schema=OFF")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA journal_mode=WAL")
        self._migrate(conn)

    def _prepare_files(self) -> None:
        path = self._path
        parent = path.parent
        if path.is_symlink() or parent.is_symlink():
            raise CooldownStoreError(f"Refusing symlinked state path: {path}")
        if path.is_dir():
            raise CooldownStoreError(f"State database path is a directory: {path}")
        try:
            if not parent.exists():
                parent.mkdir(parents=True, exist_ok=True)
                if os.name == "posix":
                    parent.chmod(0o700)
            if sys.platform != "win32" and path.exists() and path.lstat().st_uid != os.getuid():
                raise CooldownStoreError(f"State database is owned by another user: {path}")
            flags = os.O_CREAT | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(path, flags, 0o600)
            os.close(fd)
            if os.name == "posix":
                path.chmod(0o600)
        except OSError as exc:
            raise CooldownStoreError(f"Cannot prepare state database {path}: {exc}") from exc

    def _migrate(self, conn: sqlite3.Connection) -> None:
        conn.execute("BEGIN IMMEDIATE")
        try:
            version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if version > SCHEMA_VERSION:
                raise CooldownStoreError(
                    f"State database {self._path} is version {version}, newer than the "
                    f"supported {SCHEMA_VERSION}. Upgrade SwapAI."
                )
            if version < 1:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS cooldowns (backend TEXT PRIMARY KEY, "
                    "until REAL NOT NULL, reason TEXT, source TEXT)"
                )
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS failures (backend TEXT NOT NULL, "
                    "at REAL NOT NULL, kind TEXT)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_failures_backend_at ON failures(backend, at)"
                )
                conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

    def close(self) -> None:
        self._conn.close()

    def set_cooldown(self, backend: str, until: float, reason: str, source: str) -> None:
        if not math.isfinite(until):
            raise ValueError("cooldown 'until' must be finite")
        self._conn.execute(
            "INSERT INTO cooldowns(backend, until, reason, source) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(backend) DO UPDATE SET until=excluded.until, "
            "reason=excluded.reason, source=excluded.source",
            (backend, until, _short(reason), _short(source, 20)),
        )

    def get_until(self, backend: str, now: float) -> float | None:
        row = self._conn.execute(
            "SELECT until FROM cooldowns WHERE backend = ?", (backend,)
        ).fetchone()
        if row is None:
            return None
        until = float(row[0])
        if math.isnan(until) or until <= now:
            self.clear(backend)
            return None
        return min(until, now + MAX_COOLDOWN_SECONDS)

    def earliest_reset(self, backends: Iterable[str], now: float) -> float | None:
        times = [t for b in backends if (t := self.get_until(b, now)) is not None]
        return min(times) if times else None

    def record_failure(self, backend: str, at: float, kind: str) -> None:
        self._conn.execute(
            "INSERT INTO failures(backend, at, kind) VALUES (?, ?, ?)",
            (backend, at, _short(kind, 40)),
        )
        self._conn.execute("DELETE FROM failures WHERE at < ?", (at - _FAILURE_RETENTION_SECONDS,))

    def recent_failures(self, backend: str, now: float, window: float) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) FROM failures WHERE backend = ? AND at >= ?",
            (backend, now - window),
        ).fetchone()
        return int(row[0])

    def clear(self, backend: str) -> None:
        self._conn.execute("DELETE FROM cooldowns WHERE backend = ?", (backend,))
