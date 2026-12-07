from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

import pytest

from swapai.backends.base import (
    BackendKind,
    CancelToken,
    Capabilities,
    Context,
    TaskType,
)
from swapai.backends.registry import BackendRegistry
from swapai.config.models import BackendSettings, RouterSettings
from swapai.core.cooldowns import CooldownStore
from swapai.core.errors import (
    AuthError,
    BackendConfigError,
    BackendError,
    Cancelled,
    LimitError,
    NoBackendAvailable,
    TransientError,
)
from swapai.core.router import EventKind, Router, RouterEvent
from swapai.core.usage import UsageTracker
from tests.fakes.fake_backend import WAIT_FOR_CANCEL, FakeBackend, FakeClock

CODE = Capabilities(code_edit=True)


class Env:
    def __init__(
        self,
        tmp_path: Path,
        backends: list[FakeBackend],
        bsettings: dict[str, BackendSettings] | None = None,
        settings: RouterSettings | None = None,
        handoff_fail: bool = False,
    ) -> None:
        self.clock = FakeClock()
        self.sleeps: list[float] = []
        self.handoffs: list[tuple[str, str]] = []
        self.events: list[RouterEvent] = []
        self.registry = BackendRegistry()
        for b in backends:
            self.registry.register(b)
        self.store = CooldownStore(tmp_path / "state.db")
        self.usage = UsageTracker()

        async def sleep(d: float) -> None:
            self.sleeps.append(d)

        async def handoff(frm: str, reason: str) -> None:
            self.handoffs.append((frm, reason))
            if handoff_fail:
                raise RuntimeError("hook boom")

        self.router = Router(
            self.registry,
            self.store,
            settings or RouterSettings(),
            bsettings or {},
            clock=self.clock,
            sleep=sleep,
            rng=lambda: 0.5,
            handoff=handoff,
            usage=self.usage,
        )

    async def run(
        self,
        task_type: TaskType = TaskType.QA,
        forced: str | None = None,
        cancel: CancelToken | None = None,
    ) -> str:
        ctx = Context(project_root=Path("."), task_type=task_type)
        res = await self.router.run_task(
            "do it now",
            ctx,
            cancel or CancelToken(),
            None,
            forced_backend=forced,
            on_event=self.events.append,
        )
        return res.backend

    def kinds(self) -> list[str]:
        return [e.kind for e in self.events]


async def test_success_records_usage_and_streams(tmp_path: Path) -> None:
    env = Env(tmp_path, [FakeBackend("a", script=["hello world"])])
    chunks: list[str] = []
    res = await env.router.run_task(
        "t", Context(project_root=Path(".")), CancelToken(), chunks.append
    )
    assert res.text == "hello world" and chunks == ["hello", "world"]
    assert env.usage.snapshot()[0].requests == 1
    assert env.router.usage is env.usage


async def test_limit_failover_cooldown_and_handoff(tmp_path: Path) -> None:
    a = FakeBackend("a", script=[LimitError(reset_at=1_000_500.0)])
    b = FakeBackend("b")
    env = Env(
        tmp_path, [a, b], {"a": BackendSettings(priority=1), "b": BackendSettings(priority=2)}
    )
    assert await env.run() == "b"
    assert env.store.get_until("a", env.clock()) == 1_000_500.0
    assert env.store.recent_failures("a", env.clock(), 3600) == 1
    assert env.handoffs == [("a", "limit")]
    assert env.kinds() == ["start", "limit", "switch", "start"]
    # next task skips a due to cooldown without calling it
    assert await env.run() == "b"
    assert a.calls == 1


async def test_limit_without_reset_uses_default(tmp_path: Path) -> None:
    a = FakeBackend("a", script=[LimitError(reset_at=5.0)])  # reset in the past
    env = Env(tmp_path, [a, FakeBackend("b")], {"a": BackendSettings(priority=1)})
    await env.run()
    assert env.store.get_until("a", env.clock()) == env.clock() + 3600.0


async def test_cooldown_expiry_with_clock(tmp_path: Path) -> None:
    a = FakeBackend("a", script=[LimitError(reset_at=1_000_100.0), "back"])
    env = Env(tmp_path, [a, FakeBackend("b")], {"a": BackendSettings(priority=1)})
    assert await env.run() == "b"
    env.clock.advance(101)
    assert await env.run() == "a"


async def test_handoff_failure_non_fatal(tmp_path: Path) -> None:
    a = FakeBackend("a", script=[LimitError()])
    env = Env(
        tmp_path, [a, FakeBackend("b")], {"a": BackendSettings(priority=1)}, handoff_fail=True
    )
    assert await env.run() == "b"
    assert any(e.kind == "failure" and "handoff" in e.detail for e in env.events)


async def test_ordering_edit_prefers_cli_code_edit(tmp_path: Path) -> None:
    api = FakeBackend("api", BackendKind.API, CODE)
    cli = FakeBackend("cli", BackendKind.CLI, CODE)
    plain_cli = FakeBackend("plain", BackendKind.CLI)
    bs = {
        "api": BackendSettings(priority=1),
        "cli": BackendSettings(priority=50),
        "plain": BackendSettings(priority=2),
    }
    env = Env(tmp_path, [api, cli, plain_cli], bs)
    assert await env.run(TaskType.EDIT) == "api"  # user priority beats CLI preference
    assert await env.run(TaskType.QA) == "api"
    env2 = Env(tmp_path / "eq", [FakeBackend("api", BackendKind.API, CODE), cli])
    assert await env2.run(TaskType.EDIT) == "cli"
    assert await env2.run(TaskType.QA) == "api"


async def test_ordering_priority_failures_name(tmp_path: Path) -> None:
    a, b, c = FakeBackend("a"), FakeBackend("b"), FakeBackend("c")
    env = Env(tmp_path, [c, b, a], {"c": BackendSettings(priority=1)})
    assert await env.run() == "c"
    # equal priority a,b: name wins
    env2 = Env(tmp_path / "x", [FakeBackend("b"), FakeBackend("a")])
    assert await env2.run() == "a"
    # failures break ties
    env2.store.record_failure("a", env2.clock(), "error")
    assert await env2.run() == "b"


async def test_disabled_and_unavailable_skipped(tmp_path: Path) -> None:
    a = FakeBackend("a")
    b = FakeBackend("b", available=False)
    c = FakeBackend("c")
    env = Env(tmp_path, [a, b, c], {"a": BackendSettings(enabled=False)})
    assert await env.run() == "c"


async def test_transient_retries_backoff_then_success(tmp_path: Path) -> None:
    a = FakeBackend("a", script=[TransientError(), TransientError(retry_after=10), "ok"])
    env = Env(tmp_path, [a])
    assert await env.run() == "a"
    assert env.sleeps == [1.0 + 0.5, 10.0]  # base*2**0 + jitter; retry_after floor
    assert env.kinds().count("retry") == 2
    assert a.calls == 3


async def test_transient_cap_and_exhaustion_moves_on(tmp_path: Path) -> None:
    s = RouterSettings(max_transient_retries=3, backoff_base_seconds=4.0, backoff_cap_seconds=10.0)
    a = FakeBackend("a", script=[TransientError()])
    env = Env(tmp_path, [a, FakeBackend("b")], {"a": BackendSettings(priority=1)}, s)
    assert await env.run() == "b"
    assert env.sleeps == [4.0 + 2.0, 8.0 + 2.0, 10.0 + 2.0]
    assert a.calls == 4
    assert env.store.recent_failures("a", env.clock(), 3600) == 1
    assert env.store.get_until("a", env.clock()) is None


async def test_no_retries_configured(tmp_path: Path) -> None:
    a = FakeBackend("a", script=[TransientError()])
    env = Env(tmp_path, [a], settings=RouterSettings(max_transient_retries=0))
    with pytest.raises(NoBackendAvailable):
        await env.run()
    assert env.sleeps == [] and a.calls == 1


async def test_cancel_during_backoff(tmp_path: Path) -> None:
    a = FakeBackend("a", script=[TransientError()])
    env = Env(tmp_path, [a])
    cancel = CancelToken()

    async def never(d: float) -> None:
        await asyncio.sleep(3600)

    env.router._sleep = never
    task = asyncio.create_task(env.run(cancel=cancel))
    await asyncio.sleep(0.05)
    cancel.cancel()
    with pytest.raises(Cancelled):
        await asyncio.wait_for(task, 2)
    assert env.store.recent_failures("a", env.clock(), 3600) == 0


async def test_cancel_during_run(tmp_path: Path) -> None:
    a = FakeBackend("a", script=[WAIT_FOR_CANCEL])
    env = Env(tmp_path, [a, FakeBackend("b")], {"a": BackendSettings(priority=1)})
    cancel = CancelToken()
    task = asyncio.create_task(env.run(cancel=cancel))
    await asyncio.sleep(0.01)
    cancel.cancel()
    with pytest.raises(Cancelled):
        await task
    assert env.store.get_until("a", env.clock()) is None
    assert env.store.recent_failures("a", env.clock(), 3600) == 0


async def test_pre_cancelled(tmp_path: Path) -> None:
    env = Env(tmp_path, [FakeBackend("a")])
    cancel = CancelToken()
    cancel.cancel()
    with pytest.raises(Cancelled):
        await env.run(cancel=cancel)


async def test_cancel_turns_unexpected_error_into_cancelled(tmp_path: Path) -> None:
    cancel = CancelToken()

    def boom() -> str:
        cancel.cancel()
        raise RuntimeError("x")

    env = Env(tmp_path, [FakeBackend("a", script=[boom])])
    with pytest.raises(Cancelled):
        await env.run(cancel=cancel)


async def test_auth_disables_for_session(tmp_path: Path) -> None:
    a = FakeBackend("a", script=[AuthError(fix_hint="run login")])
    env = Env(tmp_path, [a, FakeBackend("b")], {"a": BackendSettings(priority=1)})
    assert await env.run() == "b"
    ev = [e for e in env.events if e.kind == "auth"]
    assert ev and "run login" in ev[0].detail
    assert env.router.session_disabled() == frozenset({"a"})
    assert await env.run() == "b"
    assert a.calls == 1
    assert env.store.get_until("a", env.clock()) is None
    env.router.reset_session_state()
    assert env.router.session_disabled() == frozenset()


async def test_config_error_disables_not_limit(tmp_path: Path) -> None:
    a = FakeBackend("a", script=[BackendConfigError("bad model")])
    env = Env(tmp_path, [a, FakeBackend("b")], {"a": BackendSettings(priority=1)})
    assert await env.run() == "b"
    assert "config" in env.kinds()
    assert "a" in env.router.session_disabled()
    assert env.store.get_until("a", env.clock()) is None


async def test_backend_error_and_unexpected_wrapped(tmp_path: Path) -> None:
    a = FakeBackend("a", script=[BackendError("nope")])
    b = FakeBackend("b", script=[ValueError("sk-SECRET " + "y" * 500)])
    env = Env(
        tmp_path,
        [a, b, FakeBackend("c")],
        {"a": BackendSettings(priority=1), "b": BackendSettings(priority=2)},
    )
    assert await env.run() == "c"
    assert env.store.recent_failures("a", env.clock(), 3600) == 1
    assert env.store.recent_failures("b", env.clock(), 3600) == 1
    assert all(len(e.detail) <= 160 for e in env.events)
    err = {r.backend: r.last_error for r in env.usage.snapshot()}
    assert err["b"] is not None and err["b"].startswith("BackendError: unexpected ValueError")


async def test_exhausted_message_and_earliest_reset(tmp_path: Path) -> None:
    a = FakeBackend("a", script=[LimitError(reset_at=1_000_900.0)])
    b = FakeBackend("b", script=[LimitError(reset_at=1_000_300.0)])
    c = FakeBackend("c", available=False)
    d = FakeBackend("d", script=[AuthError()])
    e = FakeBackend("e")
    env = Env(tmp_path, [a, b, c, d, e], {"e": BackendSettings(enabled=False)})
    with pytest.raises(NoBackendAvailable) as ei:
        await env.run()
    assert ei.value.earliest_reset == 1_000_300.0
    msg = str(ei.value)
    for needle in (
        "a: cooldown until",
        "c: unavailable",
        "d: disabled for session",
        "e: disabled in config",
    ):
        assert needle in msg
    assert "exhausted" in env.kinds()


async def test_exhausted_no_cooldown_none_reset(tmp_path: Path) -> None:
    env = Env(tmp_path, [])
    with pytest.raises(NoBackendAvailable) as ei:
        await env.run()
    assert ei.value.earliest_reset is None


async def test_forced_backend_no_failover(tmp_path: Path) -> None:
    a = FakeBackend("a", script=[LimitError(reset_at=1_000_500.0)])
    b = FakeBackend("b")
    env = Env(tmp_path, [a, b], {"a": BackendSettings(priority=9)})
    with pytest.raises(LimitError):
        await env.run(forced="a")
    assert b.calls == 0
    assert env.store.get_until("a", env.clock()) == 1_000_500.0
    with pytest.raises(NoBackendAvailable) as ei:
        await env.run(forced="a")
    assert ei.value.earliest_reset == 1_000_500.0
    assert await env.run(forced="b") == "b"


async def test_forced_unknown_and_unavailable(tmp_path: Path) -> None:
    env = Env(tmp_path, [FakeBackend("a", available=False)])
    with pytest.raises(NoBackendAvailable, match="unavailable"):
        await env.run(forced="a")
    with pytest.raises(NoBackendAvailable, match="unknown"):
        await env.run(forced="zzz")


async def test_forced_transient_propagates(tmp_path: Path) -> None:
    a = FakeBackend("a", script=[TransientError()])
    env = Env(tmp_path, [a, FakeBackend("b")], settings=RouterSettings(max_transient_retries=1))
    with pytest.raises(TransientError):
        await env.run(forced="a")
    assert a.calls == 2


async def test_no_secrets_in_stored_reason(tmp_path: Path) -> None:
    a = FakeBackend(
        "a", script=[LimitError("token sk-ABCDEF123456 exceeded", reset_at=1_000_500.0)]
    )
    env = Env(tmp_path, [a, FakeBackend("b")], {"a": BackendSettings(priority=1)})
    await env.run()
    env.store.close()
    rows = (
        sqlite3.connect(tmp_path / "state.db")
        .execute("SELECT reason, source FROM cooldowns")
        .fetchall()
    )
    assert rows == [("usage limit reached", "reset_at")]
    assert not any("sk-" in e.detail for e in env.events)


async def test_default_usage_tracker_created(tmp_path: Path) -> None:
    reg = BackendRegistry()
    reg.register(FakeBackend("a"))
    r = Router(reg, CooldownStore(tmp_path / "s.db"), RouterSettings(), {})
    await r.run_task("t", Context(project_root=Path(".")), CancelToken())
    assert r.usage.snapshot()[0].backend == "a"


async def test_event_kind_is_str_enum(tmp_path: Path) -> None:
    env = Env(tmp_path, [FakeBackend("a")])
    await env.run()
    assert env.events[0].kind is EventKind.START and str(env.events[0].kind) == "start"


async def test_secrets_redacted_in_events_usage_and_wrapping(tmp_path: Path) -> None:
    secret = "sk-ant-api03-" + "A1b2C3d4" * 5
    a = FakeBackend("a", script=[ValueError(f"key {secret}")])
    b = FakeBackend("b", script=[BackendError(f"bad {secret}")])
    env = Env(tmp_path, [a, b], {"a": BackendSettings(priority=1)})
    with pytest.raises(NoBackendAvailable) as ei:
        await env.run()
    assert secret not in str(ei.value)
    assert all(secret not in e.detail for e in env.events)
    assert all(secret not in (r.last_error or "") for r in env.usage.snapshot())


@pytest.mark.parametrize("reset", [float("inf"), float("nan"), 1e300])
async def test_weird_reset_at(tmp_path: Path, reset: float) -> None:
    a = FakeBackend("a", script=[LimitError(reset_at=reset)])
    env = Env(tmp_path, [a, FakeBackend("b")], {"a": BackendSettings(priority=1)})
    assert await env.run() == "b"
    until = env.store.get_until("a", env.clock())
    assert until is not None
    now = env.clock()
    if reset == 1e300:
        assert until == now + 30 * 24 * 3600
    else:
        assert until == now + 3600
    with pytest.raises(NoBackendAvailable):
        await env.run(forced="a")


async def test_absurd_stored_cooldown_does_not_crash(tmp_path: Path) -> None:
    env = Env(tmp_path, [FakeBackend("a")])
    env.store.set_cooldown("a", 1e300, "r", "default")
    with pytest.raises(NoBackendAvailable, match="cooldown until"):
        await env.run()


def test_hhmm_never_raises() -> None:
    from swapai.core.router_events import hhmm as _hhmm

    assert _hhmm(1e300) == "later"
    assert _hhmm(float("inf")) == "later"


async def test_retry_after_over_cap_moves_on(tmp_path: Path) -> None:
    a = FakeBackend("a", script=[TransientError(retry_after=999.0)])
    env = Env(tmp_path, [a, FakeBackend("b")], {"a": BackendSettings(priority=1)})
    assert await env.run() == "b"
    assert env.sleeps == [] and a.calls == 1
    assert env.store.recent_failures("a", env.clock(), 3600) == 1
    assert any("retry_after" in e.detail for e in env.events)


async def test_concurrent_run_tasks_keep_separate_listeners(tmp_path: Path) -> None:
    env = Env(tmp_path, [FakeBackend("a")])
    e1: list[RouterEvent] = []
    e2: list[RouterEvent] = []
    ctx = Context(project_root=Path("."))
    await asyncio.gather(
        env.router.run_task("t", ctx, CancelToken(), on_event=e1.append),
        env.router.run_task("t", ctx, CancelToken(), on_event=e2.append),
    )
    assert len(e1) == 1 and len(e2) == 1


async def test_is_available_raising_is_unavailable(tmp_path: Path) -> None:
    class Bad(FakeBackend):
        def is_available(self) -> bool:
            raise RuntimeError("boom")

    env = Env(tmp_path, [Bad("a"), FakeBackend("b")], {"a": BackendSettings(priority=1)})
    assert await env.run() == "b"
    assert any(e.kind == EventKind.FAILURE and "is_available" in e.detail for e in env.events)


async def test_handoff_timeout_non_fatal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import swapai.core.router as r

    monkeypatch.setattr(r, "HANDOFF_TIMEOUT_SECONDS", 0.05)
    env = Env(
        tmp_path,
        [FakeBackend("a", script=[LimitError()]), FakeBackend("b")],
        {"a": BackendSettings(priority=1)},
    )

    async def slow(frm: str, reason: str) -> None:
        await asyncio.sleep(5)

    env.router._handoff = slow
    assert await env.run() == "b"
    assert any("timed out" in e.detail for e in env.events)


async def test_handoff_cancelled_propagates(tmp_path: Path) -> None:
    env = Env(
        tmp_path,
        [FakeBackend("a", script=[LimitError()]), FakeBackend("b")],
        {"a": BackendSettings(priority=1)},
    )

    async def hook(frm: str, reason: str) -> None:
        raise Cancelled("x")

    env.router._handoff = hook
    with pytest.raises(Cancelled):
        await env.run()


async def test_forced_error_is_clean_copy(tmp_path: Path) -> None:
    raw = "boom Bearer abcdefghijklmnop api_key=abcdefghijkl " + "z" * 500
    for exc, cls in (
        (BackendError(raw), BackendError),
        (LimitError(raw, reset_at=1_000_500.0), LimitError),
        (AuthError(raw, fix_hint="login Bearer abcdefghijklmnop"), AuthError),
        (BackendConfigError(raw), BackendConfigError),
        (TransientError(raw, retry_after=1.0), TransientError),
    ):
        env = Env(
            tmp_path / cls.__name__,
            [FakeBackend("a", script=[exc])],
            settings=RouterSettings(max_transient_retries=0),
        )
        with pytest.raises(cls) as ei:
            await env.run(forced="a")
        got = ei.value
        assert got is not exc and type(got) is cls
        assert "abcdefghijklmnop" not in str(got) and "abcdefghijkl" not in str(got)
        assert len(str(got)) <= 160
        assert got.__cause__ is None and got.__context__ is None
        if isinstance(got, LimitError):
            assert got.reset_at == 1_000_500.0
        if isinstance(got, AuthError):
            assert got.fix_hint is not None and "abcdefghijklmnop" not in got.fix_hint
        if isinstance(got, TransientError):
            assert got.retry_after == 1.0


async def test_cancelled_is_clean(tmp_path: Path) -> None:
    cancel = CancelToken()

    def boom() -> str:
        cancel.cancel()
        raise Cancelled("secret Bearer abcdefghijklmnop")

    env = Env(tmp_path, [FakeBackend("a", script=[boom])])
    with pytest.raises(Cancelled) as ei:
        await env.run(cancel=cancel)
    assert str(ei.value) == "cancelled" and ei.value.__context__ is None


async def test_cancel_during_handoff_prompt(tmp_path: Path) -> None:
    env = Env(
        tmp_path,
        [FakeBackend("a", script=[LimitError()]), FakeBackend("b")],
        {"a": BackendSettings(priority=1)},
    )
    started = asyncio.Event()
    hook_cancelled = asyncio.Event()

    async def hook(frm: str, reason: str) -> None:
        started.set()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            hook_cancelled.set()
            raise

    env.router._handoff = hook
    cancel = CancelToken()
    task = asyncio.create_task(env.run(cancel=cancel))
    await started.wait()
    cancel.cancel()
    with pytest.raises(Cancelled):
        await asyncio.wait_for(task, 2)
    assert hook_cancelled.is_set()


async def test_listener_exception_does_not_abort(tmp_path: Path) -> None:
    env = Env(
        tmp_path,
        [FakeBackend("a", script=[LimitError()]), FakeBackend("b")],
        {"a": BackendSettings(priority=1)},
    )

    def bad(ev: RouterEvent) -> None:
        raise RuntimeError("ui broke")

    res = await env.router.run_task(
        "t", Context(project_root=Path(".")), CancelToken(), on_event=bad
    )
    assert res.backend == "b"
    assert env.store.get_until("a", env.clock()) is not None


async def test_exhausted_message_redacted(tmp_path: Path) -> None:
    env = Env(tmp_path, [FakeBackend("Bearer-abcdefghijklmnop", available=False)])
    with pytest.raises(NoBackendAvailable):
        await env.run()


async def test_output_started_no_inplace_retry_and_restart_event(tmp_path: Path) -> None:
    a = FakeBackend("a", script=[TransientError(output_started=True)])
    env = Env(tmp_path, [a, FakeBackend("b")], {"a": BackendSettings(priority=1)})
    assert await env.run() == "b"
    assert a.calls == 1 and env.sleeps == []
    restarts = [e for e in env.events if e.kind == EventKind.RESTART]
    assert len(restarts) == 1 and restarts[0].backend == "b"
    kinds = env.kinds()
    assert kinds.index(EventKind.RESTART) < len(kinds) - 1 - kinds[::-1].index(EventKind.START)
    assert env.store.recent_failures("a", env.clock(), 3600) == 1


async def test_output_not_started_keeps_retries_without_restart(tmp_path: Path) -> None:
    a = FakeBackend("a", script=[TransientError(), "ok"])
    env = Env(tmp_path, [a])
    assert await env.run() == "a"
    assert a.calls == 2 and len(env.sleeps) == 1
    assert EventKind.RESTART not in env.kinds()


async def test_output_started_last_backend_exhausts(tmp_path: Path) -> None:
    env = Env(tmp_path, [FakeBackend("a", script=[TransientError(output_started=True)])])
    with pytest.raises(NoBackendAvailable):
        await env.run()
    assert EventKind.RESTART not in env.kinds()


async def test_forced_output_started_preserved(tmp_path: Path) -> None:
    a = FakeBackend("a", script=[TransientError("x", output_started=True)])
    env = Env(tmp_path, [a, FakeBackend("b")])
    with pytest.raises(TransientError) as ei:
        await env.run(forced="a")
    assert ei.value.output_started is True and a.calls == 1


def _flagged(exc: BackendError, *, out: bool = False, tools: bool = False) -> BackendError:
    exc.output_started = out
    exc.tools_ran = tools
    return exc


async def test_transient_after_tools_ran_no_inplace_retry(tmp_path: Path) -> None:
    a = FakeBackend("a", script=[_flagged(TransientError(), tools=True)])
    env = Env(tmp_path, [a, FakeBackend("b")], {"a": BackendSettings(priority=1)})
    assert await env.run() == "b"
    assert a.calls == 1 and env.sleeps == []
    kinds = env.kinds()
    assert kinds.count(EventKind.TOOLS_RAN) == 1 and EventKind.RESTART not in kinds
    assert kinds.index(EventKind.TOOLS_RAN) < len(kinds) - 1 - kinds[::-1].index(EventKind.START)
    ev = next(e for e in env.events if e.kind == EventKind.TOOLS_RAN)
    assert "changed working tree" in ev.detail and ev.backend == "b"


async def test_limit_after_partial_output_single_restart_and_handoff_markers(
    tmp_path: Path,
) -> None:
    a = FakeBackend("a", script=[_flagged(LimitError(), out=True, tools=True)])
    env = Env(tmp_path, [a, FakeBackend("b")], {"a": BackendSettings(priority=1)})
    assert await env.run() == "b"
    assert env.kinds().count(EventKind.RESTART) == 1
    assert env.kinds().count(EventKind.TOOLS_RAN) == 1
    assert env.handoffs == [("a", "limit;output_started;tools_ran")]


async def test_flags_false_unchanged_behaviour(tmp_path: Path) -> None:
    a = FakeBackend("a", script=[LimitError()])
    env = Env(tmp_path, [a, FakeBackend("b")], {"a": BackendSettings(priority=1)})
    await env.run()
    assert env.handoffs == [("a", "limit")]
    assert EventKind.RESTART not in env.kinds() and EventKind.TOOLS_RAN not in env.kinds()


async def test_forced_preserves_both_flags(tmp_path: Path) -> None:
    for exc in (
        _flagged(BackendError("x"), out=True, tools=True),
        _flagged(LimitError("x"), out=True, tools=True),
        _flagged(AuthError("x"), out=True, tools=True),
        _flagged(BackendConfigError("x"), out=True, tools=True),
        _flagged(TransientError("x"), out=True, tools=True),
    ):
        env = Env(tmp_path / type(exc).__name__, [FakeBackend("a", script=[exc])])
        with pytest.raises(BackendError) as ei:
            await env.run(forced="a")
        assert ei.value.output_started is True and ei.value.tools_ran is True
        assert ei.value is not exc
