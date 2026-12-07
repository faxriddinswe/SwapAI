from __future__ import annotations

import multiprocessing
import os
import sqlite3
import sys
import threading
import time
from pathlib import Path
from typing import Any, cast

import pytest

from swapai.core.cooldowns import CooldownStore, CooldownStoreError, default_db_path


def test_set_get_and_expiry(tmp_path: Path) -> None:
    s = CooldownStore(tmp_path / "state.db")
    s.set_cooldown("a", 200.0, "usage limit", "reset_at")
    assert s.get_until("a", 100.0) == 200.0
    assert s.get_until("a", 200.0) is None
    assert s.get_until("a", 100.0) is None  # cleaned up
    assert s.get_until("missing", 1.0) is None


def test_overwrite_and_clear(tmp_path: Path) -> None:
    s = CooldownStore(tmp_path / "state.db")
    s.set_cooldown("a", 200.0, "r", "default")
    s.set_cooldown("a", 300.0, "r", "reset_at")
    assert s.get_until("a", 1.0) == 300.0
    s.clear("a")
    assert s.get_until("a", 1.0) is None


def test_persists_across_instances(tmp_path: Path) -> None:
    path = tmp_path / "sub" / "state.db"
    s1 = CooldownStore(path)
    s1.set_cooldown("a", 500.0, "r", "default")
    s1.record_failure("a", 90.0, "limit")
    s1.close()
    s2 = CooldownStore(path)
    assert s2.get_until("a", 100.0) == 500.0
    assert s2.recent_failures("a", 100.0, 60.0) == 1


def test_earliest_reset(tmp_path: Path) -> None:
    s = CooldownStore(tmp_path / "state.db")
    s.set_cooldown("a", 500.0, "r", "default")
    s.set_cooldown("b", 300.0, "r", "default")
    s.set_cooldown("c", 50.0, "r", "default")
    assert s.earliest_reset(["a", "b", "c", "d"], 100.0) == 300.0
    assert s.earliest_reset(["d"], 100.0) is None


def test_recent_failures_window(tmp_path: Path) -> None:
    s = CooldownStore(tmp_path / "state.db")
    s.record_failure("a", 10.0, "error")
    s.record_failure("a", 90.0, "error")
    s.record_failure("b", 95.0, "error")
    assert s.recent_failures("a", 100.0, 20.0) == 1
    assert s.recent_failures("a", 100.0, 100.0) == 2


def test_old_failures_pruned(tmp_path: Path) -> None:
    s = CooldownStore(tmp_path / "state.db")
    s.record_failure("a", 0.0, "error")
    s.record_failure("a", 200_000.0, "error")
    assert s.recent_failures("a", 200_000.0, 1_000_000.0) == 1


def test_pragmas_and_version(tmp_path: Path) -> None:
    path = tmp_path / "state.db"
    CooldownStore(path).close()
    conn = sqlite3.connect(path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    conn.close()


def test_permissions_posix(tmp_path: Path) -> None:
    if os.name != "posix":
        return
    path = tmp_path / "newdir" / "state.db"
    CooldownStore(path).close()
    assert (path.parent.stat().st_mode & 0o777) == 0o700
    assert (path.stat().st_mode & 0o777) == 0o600


def test_reason_is_truncated_single_line(tmp_path: Path) -> None:
    path = tmp_path / "state.db"
    s = CooldownStore(path)
    s.set_cooldown("a", 500.0, "line1\nline2 " + "x" * 1000, "default")
    row = sqlite3.connect(path).execute("SELECT reason FROM cooldowns").fetchone()
    assert "\n" not in row[0]
    assert len(row[0]) <= 120


def test_sql_is_parameterized(tmp_path: Path) -> None:
    s = CooldownStore(tmp_path / "state.db")
    evil = "a'; DROP TABLE cooldowns; --"
    s.set_cooldown(evil, 500.0, "r", "default")
    assert s.get_until(evil, 1.0) == 500.0
    assert s.get_until("a", 1.0) is None


def test_default_path() -> None:
    assert default_db_path().name == "state.db"
    assert "swapai" in str(default_db_path())


def test_newer_schema_refused(tmp_path: Path) -> None:
    path = tmp_path / "state.db"
    CooldownStore(path).close()
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA user_version=99")
    conn.close()
    with pytest.raises(CooldownStoreError, match="newer"):
        CooldownStore(path)


def test_corrupt_db_wrapped(tmp_path: Path) -> None:
    path = tmp_path / "state.db"
    path.write_bytes(b"this is definitely not a sqlite database" * 50)
    with pytest.raises(CooldownStoreError, match="corrupt"):
        CooldownStore(path)


def test_symlinks_refused(tmp_path: Path) -> None:
    real = tmp_path / "real.db"
    real.write_bytes(b"")
    link = tmp_path / "link.db"
    link.symlink_to(real)
    with pytest.raises(CooldownStoreError, match="symlink"):
        CooldownStore(link)
    realdir = tmp_path / "rd"
    realdir.mkdir()
    linkdir = tmp_path / "ld"
    linkdir.symlink_to(realdir)
    with pytest.raises(CooldownStoreError, match="symlink"):
        CooldownStore(linkdir / "state.db")


def test_concurrent_first_open(tmp_path: Path) -> None:
    path = tmp_path / "fresh" / "state.db"
    errors: list[BaseException] = []
    barrier = threading.Barrier(6)

    def work() -> None:
        try:
            barrier.wait()
            CooldownStore(path).close()
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=work) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []


def test_absurd_until_clamped_and_nonfinite_rejected(tmp_path: Path) -> None:
    s = CooldownStore(tmp_path / "state.db")
    s.set_cooldown("a", 1e300, "r", "default")
    assert s.get_until("a", 100.0) == 100.0 + 30 * 24 * 3600
    with pytest.raises(ValueError):
        s.set_cooldown("a", float("nan"), "r", "default")


def test_concurrent_first_open_many_trials(tmp_path: Path) -> None:
    errors: list[BaseException] = []
    for trial in range(15):
        path = tmp_path / f"t{trial}" / "state.db"
        barrier = threading.Barrier(8)

        def work(path: Path = path, barrier: threading.Barrier = barrier) -> None:
            try:
                barrier.wait()
                CooldownStore(path).close()
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=work) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    assert errors == []


def _open_at(path: str, start: float) -> None:
    while time.time() < start:
        pass
    CooldownStore(Path(path)).close()


def test_concurrent_first_open_processes(tmp_path: Path) -> None:
    if "fork" not in multiprocessing.get_all_start_methods():
        pytest.skip("fork unavailable")
    ctx = cast("Any", multiprocessing.get_context("fork"))
    for trial in range(40):
        path = str(tmp_path / f"p{trial}" / "state.db")
        start = time.time() + 0.15
        procs = [ctx.Process(target=_open_at, args=(path, start)) for _ in range(8)]
        for p in procs:
            p.start()
        for p in procs:
            p.join()
        assert [p.exitcode for p in procs] == [0] * 8


def test_busy_vs_corrupt_messages(tmp_path: Path) -> None:
    from swapai.core import sqlite_util

    path = tmp_path / "state.db"
    path.write_bytes(b"")
    calls = 0

    def init_busy(conn: sqlite3.Connection) -> None:
        nonlocal calls
        calls += 1
        raise sqlite3.OperationalError("database is locked")

    with pytest.raises(CooldownStoreError, match="busy") as ei:
        sqlite_util.open_with_retry(
            path,
            init_busy,
            CooldownStoreError,
            total_timeout=0.05,
            sleep=lambda d: time.sleep(0.02),
        )
    assert "is corrupt" not in str(ei.value) and calls > 1


def test_directory_path_is_refused(tmp_path: Path) -> None:
    d = tmp_path / "adir"
    d.mkdir()
    with pytest.raises(CooldownStoreError, match="directory"):
        CooldownStore(d)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX ownership check only")
def test_foreign_owner_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "state.db"
    CooldownStore(path).close()
    monkeypatch.setattr(os, "getuid", lambda: os.stat(path).st_uid + 1)
    with pytest.raises(CooldownStoreError, match="another user"):
        CooldownStore(path)
