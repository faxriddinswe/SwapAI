import os
import sqlite3
import stat
import threading
from pathlib import Path

import pytest

from swapai.backends.base import Message, Usage
from swapai.core.session import SessionStore, SessionStoreError
from swapai.core.session_schema import MIGRATIONS
from swapai.security.redact import Redactor

SECRET = "super-secret-api-key-12345"  # noqa: S105


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        self.t += 1
        return self.t


@pytest.fixture
def red() -> Redactor:
    r = Redactor()
    r.register_secret(SECRET)
    return r


@pytest.fixture
def store(tmp_path: Path, red: Redactor) -> SessionStore:
    return SessionStore(tmp_path / "s.db", red, clock=Clock())


def test_session_crud(store: SessionStore) -> None:
    assert store.latest_session() is None
    a = store.create_session("t", "g")
    b = store.create_session()
    info = store.get_session(a)
    assert info is not None
    assert (info.title, info.goal, info.mode, info.created_at) == ("t", "g", "auto", 1001)
    assert store.get_session(999) is None
    latest = store.latest_session()
    assert latest is not None
    assert latest.id == b
    store.set_active_backend(a, "gemini")
    store.set_mode(a, "pinned")
    info = store.get_session(a)
    assert info is not None
    assert (info.active_backend, info.mode) == ("gemini", "pinned")
    store.close()


def test_invalid_mode_rejected(store: SessionStore) -> None:
    sid = store.create_session()
    with pytest.raises(sqlite3.IntegrityError):
        store.set_mode(sid, "weird")


def test_message_seq_and_order(store: SessionStore) -> None:
    s1, s2 = store.create_session(), store.create_session()
    assert [store.add_message(s1, "user", f"m{i}") for i in range(3)] == [1, 2, 3]
    assert store.add_message(s2, "user", "other") == 1
    assert store.add_message(s1, "assistant", "r", {"backend": "x", "n": [1]}) == 4
    msgs = store.messages(s1)
    assert [m.content for m in msgs] == ["m0", "m1", "m2", "r"]
    assert msgs[3] == Message("assistant", "r", {"backend": "x", "n": [1]})
    assert msgs[0].meta == {}
    assert [m.content for m in store.messages(s1, limit=2)] == ["m2", "r"]
    assert store.messages(s1, limit=0) == []


def test_bad_role_rejected_and_seq_not_burned(store: SessionStore) -> None:
    sid = store.create_session()
    with pytest.raises(sqlite3.IntegrityError):
        store.add_message(sid, "hacker", "x")
    assert store.add_message(sid, "user", "x") == 1


def test_unknown_session_fk(store: SessionStore) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        store.add_message(42, "user", "x")


def test_runs_handoffs_approvals_summaries(store: SessionStore) -> None:
    sid = store.create_session()
    rid = store.record_run(
        sid, "gemini", 10.5, 12.0, "ok", None, Usage(requests=1, input_tokens=3), "native-1"
    )
    rid2 = store.record_run(sid, "codex", 13, None, None)
    assert (rid, rid2) == (1, 2)
    assert store.record_handoff(sid, "gemini", "codex", "ref", "abc", True, "sha") == 1
    assert store.record_handoff(sid, None, None) == 1 + 1
    assert store.record_approval(rid, "run_command", {"cmd": "ls"}, "allow") == 1
    assert store.record_approval(None, "t", None, "deny") == 2
    store.add_summary(sid, 3, "first")
    store.add_summary(sid, 5, "second")
    assert store.latest_summary(sid) == (5, "second")
    assert store.latest_summary(999) is None
    store.close()


def test_clear_and_purge(store: SessionStore) -> None:
    sid = store.create_session("t")
    other = store.create_session("o")
    store.add_message(sid, "user", "x")
    store.add_message(other, "user", "keep")
    rid = store.record_run(sid, "b", 1, 2, "ok")
    store.record_approval(rid, "t", {"a": 1}, "allow")
    store.record_handoff(sid, "a", "b")
    store.add_summary(sid, 1, "s")
    store.clear_session(sid)
    assert store.messages(sid) == []
    assert store.latest_summary(sid) is None
    assert store.get_session(sid) is not None
    store.add_message(sid, "user", "again")
    store.clear_session(sid, purge=True)
    assert store.get_session(sid) is None
    assert [m.content for m in store.messages(other)] == ["keep"]


def test_context_manager(tmp_path: Path, red: Redactor) -> None:
    with SessionStore(tmp_path / "c.db", red) as s:
        sid = s.create_session()
    with pytest.raises(sqlite3.ProgrammingError):
        s.get_session(sid)


def test_persistence_and_pragmas(tmp_path: Path, red: Redactor) -> None:
    db = tmp_path / "p.db"
    with SessionStore(db, red) as s:
        sid = s.create_session("x")
        s.add_message(sid, "user", "hello")
    with SessionStore(db, red) as s:
        assert [m.content for m in s.messages(sid)] == ["hello"]
    conn = sqlite3.connect(db)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS)
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    conn.close()


def test_newer_db_refused(tmp_path: Path, red: Redactor) -> None:
    db = tmp_path / "n.db"
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA user_version=99")
    conn.close()
    with pytest.raises(SessionStoreError, match="newer"):
        SessionStore(db, red)


def test_migration_upgrade_path(tmp_path: Path, red: Redactor) -> None:
    db = tmp_path / "m.db"
    with SessionStore(db, red) as s:
        sid = s.create_session("keep")
    extra = (*MIGRATIONS, ("ALTER TABLE sessions ADD COLUMN note TEXT",))
    with SessionStore(db, red, migrations=extra) as s:
        assert s.get_session(sid) is not None
    conn = sqlite3.connect(db)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
    conn.close()


def test_failed_migration_rolls_back(tmp_path: Path, red: Redactor) -> None:
    db = tmp_path / "f.db"
    with pytest.raises(SessionStoreError):
        SessionStore(db, red, migrations=(("CREATE TABLE a(x)",), ("THIS IS NOT SQL",)))
    conn = sqlite3.connect(db)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 0
    conn.close()


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
def test_file_perms(tmp_path: Path, red: Redactor) -> None:
    db = tmp_path / "perm.db"
    with SessionStore(db, red) as s:
        s.add_message(s.create_session(), "user", "x")
        for suffix in ("", "-wal"):
            p = Path(str(db) + suffix)
            assert stat.S_IMODE(p.stat().st_mode) == 0o600


def test_redact_at_write_not_in_db_bytes(tmp_path: Path, red: Redactor) -> None:
    db = tmp_path / "r.db"
    bearer = "Bearer abcdefghijklmnop1234"
    s = SessionStore(db, red)
    sid = s.create_session(f"title {SECRET}", f"goal {bearer}")
    s.add_message(sid, "user", f"pasted {SECRET} and Authorization: {bearer}", {"k": SECRET})
    s.add_message(sid, "tool", "x", {"nested": {"h": [bearer]}})
    s.add_summary(sid, 1, f"sum {SECRET}")
    rid = s.record_run(sid, "b", 1, 2, "error", f"Err {SECRET}", None, f"n-{SECRET}")
    s.record_approval(
        rid, "run_command", {"cmd": f"curl -H 'Authorization: {bearer}' {SECRET}"}, "allow"
    )
    s.record_handoff(sid, "a", f"b{SECRET}", f"ref {SECRET}")
    # read raw bytes while the connection (and WAL) is still open, then after close
    raw = b"".join(
        Path(str(db) + sfx).read_bytes() for sfx in ("", "-wal") if Path(str(db) + sfx).exists()
    )
    s.close()
    raw += db.read_bytes()
    assert raw  # sanity
    assert SECRET.encode() not in raw
    assert b"abcdefghijklmnop1234" not in raw
    assert b"[REDACTED]" in raw


def test_concurrent_open_fresh_db(tmp_path: Path, red: Redactor) -> None:
    db = tmp_path / "race.db"
    errors: list[BaseException] = []
    barrier = threading.Barrier(6)

    def work() -> None:
        try:
            barrier.wait()
            with SessionStore(db, red) as s:
                s.create_session("x")
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=work) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    with SessionStore(db, red) as s:
        latest = s.latest_session()
        assert latest is not None
        assert latest.id == 6


def test_non_json_meta_redacted_before_stringify(tmp_path: Path, red: Redactor) -> None:
    db = tmp_path / "j.db"
    with SessionStore(db, red) as s:
        sid = s.create_session()
        s.add_message(
            sid,
            "tool",
            "x",
            {"b": b"supersecretvalue123", "p": Path("/x/" + SECRET), "e": ValueError(SECRET)},
        )
        msg = s.messages(sid)[0]
        raw = db.read_bytes() + Path(str(db) + "-wal").read_bytes()
    assert SECRET.encode() not in raw
    assert "supersecretvalue123" in str(msg.meta["b"])  # not a registered secret: kept
    assert SECRET not in str(msg.meta)


def test_unregistered_non_json_secret_masked(tmp_path: Path, red: Redactor) -> None:
    with SessionStore(tmp_path / "k.db", red) as s:
        sid = s.create_session()
        s.add_message(sid, "tool", "x", {"b": b"Bearer abcdefghijklmnop", "api_key": "zz"})
        meta = s.messages(sid)[0].meta
    assert "abcdefghijklmnop" not in str(meta)
    assert meta["api_key"] == "[REDACTED]"


def test_corrupt_db_friendly_error(tmp_path: Path, red: Redactor) -> None:
    db = tmp_path / "bad.db"
    db.write_bytes(b"this is definitely not a sqlite database" * 50)
    with pytest.raises(SessionStoreError, match="corrupt"):
        SessionStore(db, red)


@pytest.mark.skipif(os.name != "posix", reason="symlinks")
def test_symlinked_db_refused(tmp_path: Path, red: Redactor) -> None:
    target = tmp_path / "t.db"
    target.write_bytes(b"")
    link = tmp_path / "link.db"
    link.symlink_to(target)
    with pytest.raises(SessionStoreError, match="symlink"):
        SessionStore(link, red)
    dangling = tmp_path / "dangling.db"
    dangling.symlink_to(tmp_path / "nowhere.db")
    with pytest.raises(SessionStoreError):
        SessionStore(dangling, red)
    assert not (tmp_path / "nowhere.db").exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
def test_existing_db_chmodded(tmp_path: Path, red: Redactor) -> None:
    db = tmp_path / "e.db"
    db.write_bytes(b"")
    db.chmod(0o644)
    SessionStore(db, red).close()
    assert stat.S_IMODE(db.stat().st_mode) == 0o600


def test_store_is_single_thread(tmp_path: Path, red: Redactor) -> None:
    errors: list[BaseException] = []
    with SessionStore(tmp_path / "t.db", red) as s:

        def use() -> None:
            try:
                s.create_session()
            except BaseException as exc:
                errors.append(exc)

        t = threading.Thread(target=use)
        t.start()
        t.join()
    assert len(errors) == 1
    assert isinstance(errors[0], sqlite3.ProgrammingError)


def test_trusted_schema_off(store: SessionStore) -> None:
    row = store._conn.execute("PRAGMA trusted_schema").fetchone()
    assert row[0] == 0


def _proc_open(args: tuple[str, int]) -> str:
    db, trial = args
    try:
        with SessionStore(Path(db), Redactor()) as s:
            s.create_session(f"t{trial}")
    except BaseException as exc:
        return f"{type(exc).__name__}: {exc}"
    return ""


def test_concurrent_open_many_trials_threads(tmp_path: Path, red: Redactor) -> None:
    failures: list[str] = []
    for trial in range(15):
        db = tmp_path / f"t{trial}.db"
        barrier = threading.Barrier(8)

        def work(db: Path = db, barrier: threading.Barrier = barrier) -> None:
            try:
                barrier.wait()
                SessionStore(db, red).close()
            except BaseException as exc:
                failures.append(repr(exc))

        threads = [threading.Thread(target=work) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    assert failures == []


def test_concurrent_open_many_trials_processes(tmp_path: Path) -> None:
    import multiprocessing

    ctx = multiprocessing.get_context("spawn")
    failures: list[str] = []
    with ctx.Pool(8) as pool:
        for trial in range(40):
            db = str(tmp_path / f"p{trial}.db")
            failures += [r for r in pool.map(_proc_open, [(db, trial)] * 8, chunksize=1) if r]
    assert failures == []


def test_busy_is_not_reported_as_corrupt(
    tmp_path: Path, red: Redactor, monkeypatch: pytest.MonkeyPatch
) -> None:
    import swapai.core.session as mod

    monkeypatch.setattr(mod, "_OPEN_BUDGET_SECONDS", 0.2)
    db = tmp_path / "busy.db"
    SessionStore(db, red).close()
    blocker = sqlite3.connect(db, isolation_level=None)
    blocker.execute("BEGIN EXCLUSIVE")
    try:
        monkeypatch.setattr(
            mod.SessionStore,
            "_migrate",
            lambda *a, **k: (_ for _ in ()).throw(sqlite3.OperationalError("database is locked")),
        )
        with pytest.raises(SessionStoreError, match="busy") as ei:
            SessionStore(db, red)
        assert "corrupt" not in str(ei.value)
    finally:
        blocker.close()


def test_other_operational_error_not_corrupt(tmp_path: Path, red: Redactor) -> None:
    with pytest.raises(SessionStoreError) as ei:
        SessionStore(tmp_path / "x.db", red, migrations=(("NOT SQL",),))
    assert "corrupt" not in str(ei.value)


@pytest.mark.skipif(os.name != "posix", reason="symlinks")
def test_symlinked_parent_refused(tmp_path: Path, red: Redactor) -> None:
    (tmp_path / "real").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "real")
    with pytest.raises(SessionStoreError, match="symlink"):
        SessionStore(tmp_path / "link" / "s.db", red)


@pytest.mark.skipif(os.name != "posix", reason="POSIX ownership")
def test_foreign_owner_refused(
    tmp_path: Path, red: Redactor, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "o.db"
    db.write_bytes(b"")
    monkeypatch.setattr(os, "getuid", lambda: os.stat(db).st_uid + 1)
    with pytest.raises(SessionStoreError, match="not owned"):
        SessionStore(db, red)
