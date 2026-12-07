"""Small SQLite helpers shared by stores: bounded retry around first open + migration."""

from __future__ import annotations

import random
import sqlite3
import time
from collections.abc import Callable
from pathlib import Path


def is_busy_error(exc: sqlite3.Error) -> bool:
    text = str(exc).lower()
    return "locked" in text or "busy" in text


def open_with_retry(
    path: Path,
    init: Callable[[sqlite3.Connection], None],
    make_error: Callable[[str], Exception],
    *,
    total_timeout: float = 5.0,
    sleep: Callable[[float], None] = time.sleep,
    rng: Callable[[], float] = random.random,
) -> sqlite3.Connection:
    """Open ``path`` and run ``init`` (pragmas + migration), retrying on lock contention.

    ``PRAGMA journal_mode=WAL`` is not covered by busy_timeout, so concurrent first opens can
    see "database is locked"; the whole sequence is retried for ``total_timeout`` seconds.
    A persistent lock yields a "busy" error; only genuine DatabaseErrors say "corrupt".
    Exceptions raised by ``init`` that are not sqlite errors propagate unchanged.
    """
    deadline = time.monotonic() + total_timeout
    while True:
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(path, isolation_level=None, timeout=2.0)
            init(conn)
            return conn
        except sqlite3.DatabaseError as exc:
            if conn is not None:
                conn.close()
            if isinstance(exc, sqlite3.OperationalError) and is_busy_error(exc):
                if time.monotonic() >= deadline:
                    raise make_error(
                        f"State database {path} is busy; another SwapAI process is using it, "
                        "try again."
                    ) from None
                sleep(0.02 + rng() * 0.08)
                continue
            if isinstance(exc, sqlite3.OperationalError):
                raise make_error(f"Cannot open state database {path} ({exc}).") from None
            raise make_error(
                f"State database {path} is corrupt or not a SwapAI database "
                f"({type(exc).__name__}). Move or delete it to reset."
            ) from None
        except BaseException:
            if conn is not None:
                conn.close()
            raise
