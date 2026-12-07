"""Integration: real Router + CooldownStore + SessionStore with FakeBackend (FR-20..27)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from swapai.backends.base import (
    BackendKind,
    CancelToken,
    Capabilities,
    ChunkCallback,
    Context,
    Result,
    TaskType,
)
from swapai.backends.registry import BackendRegistry
from swapai.config.models import BackendSettings, RouterSettings
from swapai.core.cooldowns import CooldownStore
from swapai.core.errors import (
    AuthError,
    Cancelled,
    LimitError,
    NoBackendAvailable,
    SwapAIError,
    TransientError,
)
from swapai.core.router import Router, RouterEvent
from swapai.core.session import SessionStore
from swapai.security.redact import Redactor
from tests.fakes.fake_backend import WAIT_FOR_CANCEL, FakeBackend, FakeClock

SECRET = "integration-secret-key-98765"  # noqa: S105
BEARER_BODY = "zyxwvutsrqponmlk98765"
BEARER = f"Bearer {BEARER_BODY}"
T0 = 1_000_000.0


class Harness:
    def __init__(
        self,
        tmp_path: Path,
        backends: list[FakeBackend],
        bsettings: dict[str, BackendSettings] | None = None,
        settings: RouterSettings | None = None,
        *,
        hook_raises: bool = False,
        db_name: str = "state.db",
    ) -> None:
        self.tmp_path = tmp_path
        self.clock = FakeClock(T0)
        self.sleeps: list[float] = []
        self.handoffs: list[tuple[str, str]] = []
        self.events: list[RouterEvent] = []
        self.registry = BackendRegistry()
        for b in backends:
            self.registry.register(b)
        self.cooldowns = CooldownStore(tmp_path / db_name)
        self.hook_raises = hook_raises
        self.router = self.make_router(self.registry, self.cooldowns, bsettings, settings)

    async def _sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)

    async def _handoff(self, frm: str, reason: str) -> None:
        self.handoffs.append((frm, reason))
        if self.hook_raises:
            raise RuntimeError("hook exploded")

    def make_router(
        self,
        registry: BackendRegistry,
        cooldowns: CooldownStore,
        bsettings: dict[str, BackendSettings] | None = None,
        settings: RouterSettings | None = None,
    ) -> Router:
        return Router(
            registry,
            cooldowns,
            settings or RouterSettings(),
            bsettings or {},
            clock=self.clock,
            sleep=self._sleep,
            rng=lambda: 0.5,
            handoff=self._handoff,
        )

    async def run(
        self,
        task_type: TaskType = TaskType.QA,
        forced: str | None = None,
        cancel: CancelToken | None = None,
        router: Router | None = None,
    ) -> str:
        ctx = Context(project_root=self.tmp_path, task_type=task_type)
        res = await (router or self.router).run_task(
            "do the thing",
            ctx,
            cancel or CancelToken(),
            None,
            forced_backend=forced,
            on_event=self.events.append,
        )
        return res.backend


PRIO = {"a": BackendSettings(priority=1), "b": BackendSettings(priority=2)}


async def test_limit_failover_cooldown_persist_and_recovery(tmp_path: Path) -> None:
    """FR-20/21/22: limit -> B continues, hook once, cooldown persisted, A returns after T."""
    reset = T0 + 600
    a = FakeBackend("a", script=[LimitError(reset_at=reset), "a-ok"])
    b = FakeBackend("b")
    h = Harness(tmp_path, [a, b], PRIO)
    assert await h.run() == "b"
    assert h.handoffs == [("a", "limit")]
    assert h.cooldowns.get_until("a", h.clock()) == reset
    assert any(e.kind == "switch" and e.backend == "b" for e in h.events)
    assert await h.run() == "b"  # A skipped while cooling down
    assert a.calls == 1
    h.clock.advance(601)
    assert await h.run() == "a"
    assert h.handoffs == [("a", "limit")]


async def test_limit_without_reset_uses_default_cooldown(tmp_path: Path) -> None:
    """FR-21: no reset_at -> cooldown_seconds_if_no_reset from settings."""
    h = Harness(
        tmp_path,
        [FakeBackend("a", script=[LimitError()]), FakeBackend("b")],
        PRIO,
        RouterSettings(cooldown_seconds_if_no_reset=123.0),
    )
    await h.run()
    assert h.cooldowns.get_until("a", T0) == T0 + 123.0


async def test_all_exhausted_reports_earliest_and_reasons(tmp_path: Path) -> None:
    """FR-23: NoBackendAvailable has min reset and names each backend's reason."""
    a = FakeBackend("a", script=[LimitError(reset_at=T0 + 900)])
    b = FakeBackend("b", script=[LimitError(reset_at=T0 + 300)])
    h = Harness(tmp_path, [a, b], PRIO)
    with pytest.raises(NoBackendAvailable) as ei:
        await h.run()
    assert ei.value.earliest_reset == T0 + 300
    msg = str(ei.value)
    assert "a: " in msg and "b: " in msg and "cooldown" in msg
    with pytest.raises(NoBackendAvailable) as ei2:
        await h.run()
    assert ei2.value.earliest_reset == T0 + 300


async def test_auth_error_session_disable_not_persisted(tmp_path: Path) -> None:
    """FR-24: AuthError disables for session only; hint in event; reset restores."""
    a = FakeBackend("a", script=[AuthError(fix_hint="run `a login`"), "a-ok"])
    h = Harness(tmp_path, [a, FakeBackend("b")], PRIO)
    assert await h.run() == "b"
    assert h.router.session_disabled() == frozenset({"a"})
    assert h.cooldowns.get_until("a", T0) is None
    assert any(e.kind == "auth" and "run `a login`" in e.detail for e in h.events)
    assert await h.run() == "b"
    assert a.calls == 1
    h.router.reset_session_state()
    assert await h.run() == "a"


async def test_transient_retries_exponential_backoff(tmp_path: Path) -> None:
    """FR-25: two transient errors then success -> backoff 1.5s, 2.5s on same backend."""
    a = FakeBackend("a", script=[TransientError(), TransientError(), "fine"])
    h = Harness(tmp_path, [a, FakeBackend("b")], PRIO)
    assert await h.run() == "a"
    assert h.sleeps == [1.5, 2.5]
    assert a.calls == 3
    assert h.handoffs == []


async def test_transient_beyond_max_moves_to_next_backend(tmp_path: Path) -> None:
    """FR-25: exhausted retries -> next backend, failure recorded, no cooldown."""
    a = FakeBackend("a", script=[TransientError()])
    h = Harness(tmp_path, [a, FakeBackend("b")], PRIO)
    assert await h.run() == "b"
    assert a.calls == 3  # initial + 2 retries
    assert h.sleeps == [1.5, 2.5]
    assert h.cooldowns.recent_failures("a", T0, 3600) == 1
    assert h.cooldowns.get_until("a", T0) is None


async def _wait_until(pred: object, tries: int = 200) -> None:
    assert callable(pred)
    for _ in range(tries):
        if pred():
            return
        await asyncio.sleep(0)
    raise AssertionError("condition never met")


async def test_cancel_mid_task_no_cooldown_and_reusable(tmp_path: Path) -> None:
    """FR-26: cancel while backend awaits -> Cancelled, no state change, router reusable."""
    a = FakeBackend("a", script=[WAIT_FOR_CANCEL, "again"])
    h = Harness(tmp_path, [a, FakeBackend("b")], PRIO)
    token = CancelToken()
    task = asyncio.create_task(h.run(cancel=token))
    await _wait_until(lambda: a.calls == 1)
    token.cancel()
    with pytest.raises(Cancelled):
        await task
    assert h.cooldowns.get_until("a", T0) is None
    assert h.cooldowns.recent_failures("a", T0, 3600) == 0
    assert h.handoffs == [] and h.router.session_disabled() == frozenset()
    assert await h.run() == "a"


async def test_cancel_during_backoff_sleep(tmp_path: Path) -> None:
    """FR-26: cancel while waiting in retry backoff raises Cancelled, nothing recorded."""
    a = FakeBackend("a", script=[TransientError()])
    h = Harness(tmp_path, [a, FakeBackend("b")], PRIO)
    started = asyncio.Event()

    async def blocking_sleep(seconds: float) -> None:
        started.set()
        await asyncio.Event().wait()

    router = Router(
        h.registry,
        h.cooldowns,
        RouterSettings(),
        PRIO,
        clock=h.clock,
        sleep=blocking_sleep,
        rng=lambda: 0.5,
    )
    token = CancelToken()
    task = asyncio.create_task(h.run(cancel=token, router=router))
    await started.wait()
    token.cancel()
    with pytest.raises(Cancelled):
        await task
    assert h.cooldowns.recent_failures("a", T0, 3600) == 0
    assert h.cooldowns.get_until("a", T0) is None
    assert a.calls == 1


async def test_resume_after_restart(tmp_path: Path) -> None:
    """FR-22/FR-30: cooldown and session messages survive new store/router instances."""
    red = Redactor()
    reset = T0 + 5000
    h = Harness(
        tmp_path, [FakeBackend("a", script=[LimitError(reset_at=reset)]), FakeBackend("b")], PRIO
    )
    sessions = SessionStore(tmp_path / "sessions.db", red)
    sid = sessions.create_session("t")
    sessions.add_message(sid, "user", "hello")
    sessions.add_message(sid, "assistant", "hi")
    assert await h.run() == "b"
    h.cooldowns.close()
    sessions.close()

    a2, b2 = FakeBackend("a"), FakeBackend("b")
    h2 = Harness(tmp_path, [a2, b2], PRIO)
    h2.clock.now = T0 + 10
    assert await h2.run() == "b"
    assert a2.calls == 0
    with SessionStore(tmp_path / "sessions.db", red) as s2:
        msgs = s2.messages(sid)
    assert [(m.role, m.content) for m in msgs] == [("user", "hello"), ("assistant", "hi")]


async def test_session_recording_redacts_secrets(tmp_path: Path) -> None:
    """FR-30/FR-70: secrets and Bearer tokens never reach raw DB, WAL or SHM bytes."""
    red = Redactor()
    red.register_secret(SECRET)
    db = tmp_path / "sessions.db"
    sessions = SessionStore(db, red)
    sid = sessions.create_session("work")
    a = FakeBackend(
        "a",
        script=[LimitError(f"limit hit key={SECRET} Authorization: {BEARER}", reset_at=T0 + 60)],
    )
    b = FakeBackend("b", script=[f"answer with {SECRET} and {BEARER}"])
    h = Harness(tmp_path, [a, b], PRIO)
    sessions.add_message(sid, "user", "do the thing")
    ctx = Context(project_root=tmp_path)
    started = h.clock()
    try:
        res = await h.router.run_task("do the thing", ctx, CancelToken())
    except SwapAIError as exc:  # pragma: no cover - not expected
        sessions.record_run(sid, "?", started, h.clock(), "error", str(exc))
        raise
    sessions.record_run(sid, "a", started, started, "limit", f"LimitError {SECRET} {BEARER}")
    sessions.record_run(sid, res.backend, started, h.clock(), "ok", None, res.usage)
    sessions.add_message(sid, "assistant", res.text, {"backend": res.backend})
    raw = b""
    for sfx in ("", "-wal", "-shm"):
        p = Path(str(db) + sfx)
        if p.exists():
            raw += p.read_bytes()
    sessions.close()
    raw += db.read_bytes()
    assert b"[REDACTED]" in raw
    assert SECRET.encode() not in raw
    assert BEARER_BODY.encode() not in raw
    with SessionStore(db, red) as again:
        assert SECRET not in again.messages(sid)[-1].content


async def test_forced_backend_no_failover(tmp_path: Path) -> None:
    """FR-27: forced backend never fails over; limit error raised and cooldown recorded."""
    a = FakeBackend("a", script=[LimitError(reset_at=T0 + 77)])
    b = FakeBackend("b")
    h = Harness(tmp_path, [a, b], PRIO)
    with pytest.raises(LimitError):
        await h.run(forced="a")
    assert b.calls == 0
    assert h.cooldowns.get_until("a", T0) == T0 + 77
    with pytest.raises(NoBackendAvailable) as ei:
        await h.run(forced="a")
    assert ei.value.earliest_reset == T0 + 77
    assert b.calls == 0


async def test_edit_prefers_cli_code_edit_backend(tmp_path: Path) -> None:
    """FR-20: edit tasks prefer CLI code_edit; QA follows priority only."""
    api = FakeBackend("api", BackendKind.API, Capabilities(code_edit=True))
    cli = FakeBackend("cli", BackendKind.CLI, Capabilities(code_edit=True))
    h = Harness(tmp_path, [api, cli], {})  # equal priority: CLI preference is a tiebreaker
    assert await h.run(TaskType.EDIT) == "cli"
    assert await h.run(TaskType.QA) == "api"


async def test_priority_tie_broken_by_fewer_failures(tmp_path: Path) -> None:
    """FR-20: equal priority -> backend with fewer recent failures first."""
    h = Harness(tmp_path, [FakeBackend("a"), FakeBackend("b")])
    h.cooldowns.record_failure("a", T0 - 10, "error")
    assert await h.run() == "b"
    h.clock.advance(7200)  # failure falls out of the window
    assert await h.run() == "a"


async def test_handoff_hook_exception_does_not_break_failover(tmp_path: Path) -> None:
    """FR-22: a raising handoff hook is contained; failover still succeeds."""
    h = Harness(
        tmp_path,
        [FakeBackend("a", script=[LimitError(reset_at=T0 + 60)]), FakeBackend("b")],
        PRIO,
        hook_raises=True,
    )
    assert await h.run() == "b"
    assert h.handoffs == [("a", "limit")]
    assert h.cooldowns.get_until("a", T0) == T0 + 60


async def test_two_routers_share_cooldown_file(tmp_path: Path) -> None:
    """FR-22: cooldown set via one connection is honoured by a second Router."""
    h = Harness(
        tmp_path, [FakeBackend("a", script=[LimitError(reset_at=T0 + 500)]), FakeBackend("b")], PRIO
    )
    reg2 = BackendRegistry()
    a2, b2 = FakeBackend("a"), FakeBackend("b")
    reg2.register(a2)
    reg2.register(b2)
    store2 = CooldownStore(tmp_path / "state.db")
    router2 = h.make_router(reg2, store2, PRIO)
    assert await h.run(router=router2) == "a"  # nothing cooling yet
    assert await h.run() == "b"  # router 1 hits limit
    assert await h.run(router=router2) == "b"
    assert a2.calls == 1


async def test_stream_half_then_limit_fails_over_with_restart(tmp_path: Path) -> None:
    """Partial output streamed, then a limit: RESTART precedes the next backend's output."""

    class HalfThenLimit(FakeBackend):
        async def run(
            self,
            task: str,
            context: Context,
            cancel: CancelToken,
            on_chunk: ChunkCallback | None = None,
        ) -> Result:
            self.calls += 1
            if on_chunk is not None:
                on_chunk("partial")
            err = LimitError(reset_at=T0 + 600)
            err.output_started = True
            raise err

    a = HalfThenLimit("a")
    h = Harness(tmp_path, [a, FakeBackend("b")], PRIO)
    assert await h.run() == "b"
    kinds = [str(e.kind) for e in h.events]
    assert kinds.count("restart") == 1
    assert kinds.index("restart") < max(i for i, k in enumerate(kinds) if k == "start")
    assert h.handoffs == [("a", "limit;output_started")]
    assert h.cooldowns.get_until("a", T0) == T0 + 600
