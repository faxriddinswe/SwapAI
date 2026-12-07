"""Failover router (FR-20..27). Classifies typed errors only; never parses raw output.

Candidate ordering: user priority first (lower number first); for EDIT tasks a CLI backend with
code_edit capability wins ties at equal priority; then fewest recent failures; then name.
"""

from __future__ import annotations

import asyncio
import contextlib
import math
import random
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from swapai.backends.base import (
    Backend,
    BackendKind,
    CancelToken,
    ChunkCallback,
    Context,
    Result,
    TaskType,
)
from swapai.backends.registry import BackendRegistry
from swapai.config.models import BackendSettings, RouterSettings
from swapai.core.cooldowns import MAX_COOLDOWN_SECONDS, CooldownStore
from swapai.core.errors import (
    AuthError,
    BackendConfigError,
    BackendError,
    Cancelled,
    LimitError,
    NoBackendAvailable,
    TransientError,
)
from swapai.core.usage import UsageTracker
from swapai.security.redact import get_default_redactor

HandoffHook = Callable[[str, str], Awaitable[None]]
SleepFn = Callable[[float], Awaitable[None]]
_DETAIL_MAX = 160
HANDOFF_TIMEOUT_SECONDS = 30.0


class EventKind(StrEnum):
    START = "start"
    LIMIT = "limit"
    SWITCH = "switch"
    RETRY = "retry"
    AUTH = "auth"
    CONFIG = "config"
    FAILURE = "failure"
    EXHAUSTED = "exhausted"


EventListener = Callable[["RouterEvent"], None]


@dataclass(frozen=True)
class RouterEvent:
    kind: EventKind
    backend: str
    detail: str


def _short(text: str) -> str:
    """Redact, collapse whitespace and truncate. Safe for events and stored strings."""
    return " ".join(get_default_redactor().redact(text).split())[:_DETAIL_MAX]


def _redact(text: str) -> str:
    return get_default_redactor().redact(text)


def _clean(exc: BackendError) -> BackendError:
    """Fresh copy of ``exc`` (same class family) with redacted, truncated text; no chaining."""
    msg = _short(str(exc))
    if isinstance(exc, LimitError):
        return LimitError(msg, reset_at=exc.reset_at, backend=exc.backend)
    if isinstance(exc, AuthError):
        hint = _short(exc.fix_hint) if exc.fix_hint else None
        return AuthError(msg, fix_hint=hint, backend=exc.backend)
    if isinstance(exc, TransientError):
        return TransientError(msg, retry_after=exc.retry_after, backend=exc.backend)
    if isinstance(exc, BackendConfigError):
        return BackendConfigError(msg, backend=exc.backend)
    return BackendError(msg, backend=exc.backend)


def _hhmm(epoch: float) -> str:
    try:
        return datetime.fromtimestamp(epoch).strftime("%H:%M")
    except (OverflowError, OSError, ValueError):
        return "later"


class Router:
    def __init__(
        self,
        registry: BackendRegistry,
        cooldowns: CooldownStore,
        settings: RouterSettings,
        backend_settings: Mapping[str, BackendSettings],
        *,
        clock: Callable[[], float] = time.time,
        sleep: SleepFn = asyncio.sleep,
        rng: Callable[[], float] = random.random,
        handoff: HandoffHook | None = None,
        usage: UsageTracker | None = None,
    ) -> None:
        self._registry = registry
        self._cooldowns = cooldowns
        self._settings = settings
        self._bsettings = backend_settings
        self._clock = clock
        self._sleep = sleep
        self._rng = rng
        self._handoff = handoff
        self.usage = usage if usage is not None else UsageTracker()
        self._disabled: dict[str, str] = {}

    # -- session state -------------------------------------------------
    def session_disabled(self) -> frozenset[str]:
        return frozenset(self._disabled)

    def reset_session_state(self) -> None:
        self._disabled.clear()

    # -- helpers -------------------------------------------------------
    @staticmethod
    def _emit(listener: EventListener | None, kind: EventKind, backend: str, detail: str) -> None:
        if listener is not None:
            # a broken UI callback must not abort routing
            with contextlib.suppress(Exception):
                listener(RouterEvent(kind, backend, _short(detail)))

    def _settings_for(self, name: str) -> BackendSettings:
        return self._bsettings.get(name, BackendSettings())

    def _skip_reason(
        self, backend: Backend, now: float, listener: EventListener | None
    ) -> str | None:
        name = backend.name
        if not self._settings_for(name).enabled:
            return "disabled in config"
        if name in self._disabled:
            return f"disabled for session ({self._disabled[name]})"
        until = self._cooldowns.get_until(name, now)
        if until is not None:
            return f"cooldown until {_hhmm(until)}"
        try:
            available = backend.is_available()
        except Exception as exc:
            self._emit(
                listener, EventKind.FAILURE, name, f"is_available failed: {type(exc).__name__}"
            )
            return "unavailable (check failed)"
        return None if available else "unavailable"

    def _order_key(
        self, backend: Backend, task_type: TaskType, now: float
    ) -> tuple[int, int, int, str]:
        caps = backend.capabilities
        prefer = task_type is TaskType.EDIT and caps.code_edit and backend.kind is BackendKind.CLI
        fails = self._cooldowns.recent_failures(
            backend.name, now, self._settings.failure_window_seconds
        )
        return (self._settings_for(backend.name).priority, 0 if prefer else 1, fails, backend.name)

    def _candidates(
        self, task_type: TaskType, tried: set[str], listener: EventListener | None
    ) -> tuple[list[Backend], dict[str, str]]:
        now = self._clock()
        ok: list[Backend] = []
        reasons: dict[str, str] = {}
        for b in self._registry.all():
            reason = self._skip_reason(b, now, listener)
            if reason is None and b.name in tried:
                reason = "failed this task"
            if reason is None:
                ok.append(b)
            else:
                reasons[b.name] = reason
        ok.sort(key=lambda b: self._order_key(b, task_type, now))
        return ok, reasons

    def _exhausted(
        self, reasons: dict[str, str], listener: EventListener | None
    ) -> NoBackendAvailable:
        names = self._registry.names()
        earliest = self._cooldowns.earliest_reset(names, self._clock())
        detail = "; ".join(f"{n}: {reasons.get(n, 'unknown')}" for n in names)
        msg = _redact(f"No backend available ({detail or 'none registered'})")
        self._emit(listener, EventKind.EXHAUSTED, "", msg)
        return NoBackendAvailable(msg, earliest_reset=earliest)

    async def _wait(self, seconds: float, cancel: CancelToken) -> None:
        sleeper = asyncio.ensure_future(self._sleep(seconds))
        waiter = asyncio.ensure_future(cancel.wait())
        try:
            await asyncio.wait({sleeper, waiter}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in (sleeper, waiter):
                t.cancel()
            await asyncio.gather(sleeper, waiter, return_exceptions=True)
        if cancel.cancelled:
            raise Cancelled("cancelled")

    def _backoff(self, attempt: int, exc: TransientError) -> float:
        s = self._settings
        delay = min(s.backoff_cap_seconds, s.backoff_base_seconds * 2.0**attempt)
        delay += self._rng() * s.backoff_base_seconds
        if exc.retry_after is not None and math.isfinite(exc.retry_after):
            delay = max(delay, exc.retry_after)
        return delay

    def _retry_after_too_long(self, exc: TransientError) -> bool:
        ra = exc.retry_after
        if ra is None:
            return False
        return not math.isfinite(ra) or ra > self._settings.backoff_cap_seconds

    async def _run_with_retries(
        self,
        backend: Backend,
        task: str,
        context: Context,
        cancel: CancelToken,
        on_chunk: ChunkCallback | None,
        listener: EventListener | None,
    ) -> Result:
        attempt = 0
        while True:
            if cancel.cancelled:
                raise Cancelled("cancelled")
            try:
                return await backend.run(task, context, cancel, on_chunk)
            except Cancelled:
                raise
            except TransientError as exc:
                if cancel.cancelled:
                    raise Cancelled("cancelled") from exc
                if attempt >= self._settings.max_transient_retries:
                    raise
                if self._retry_after_too_long(exc):
                    self._emit(
                        listener,
                        EventKind.FAILURE,
                        backend.name,
                        "retry_after exceeds cap; moving on",
                    )
                    raise
                delay = self._backoff(attempt, exc)
                attempt += 1
                self._emit(
                    listener, EventKind.RETRY, backend.name, f"retry {attempt} in {delay:.1f}s"
                )
                await self._wait(delay, cancel)
            except BackendError:
                raise
            except Exception as exc:
                if cancel.cancelled:
                    raise Cancelled("cancelled") from exc
                raise BackendError(
                    f"unexpected {type(exc).__name__}: {_short(str(exc))[:80]}",
                    backend=backend.name,
                ) from None

    def _limit_until(self, exc: LimitError, now: float) -> tuple[float, str]:
        reset = exc.reset_at
        if reset is not None and math.isfinite(reset) and reset > now:
            return min(reset, now + MAX_COOLDOWN_SECONDS), "reset_at"
        default = min(self._settings.cooldown_seconds_if_no_reset, MAX_COOLDOWN_SECONDS)
        return now + default, "default"

    async def _run_handoff(
        self, name: str, cancel: CancelToken, listener: EventListener | None
    ) -> None:
        if self._handoff is None:
            return
        hook = asyncio.ensure_future(self._handoff(name, "limit"))
        waiter = asyncio.ensure_future(cancel.wait())
        try:
            await asyncio.wait(
                {hook, waiter},
                timeout=HANDOFF_TIMEOUT_SECONDS,
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            for t in (hook, waiter):
                if not t.done():
                    t.cancel()
            await asyncio.gather(hook, waiter, return_exceptions=True)
        if cancel.cancelled:
            raise Cancelled("cancelled")
        if hook.cancelled():
            self._emit(listener, EventKind.FAILURE, name, "handoff hook timed out")
            return
        hook_exc = hook.exception()
        if isinstance(hook_exc, Cancelled):
            raise Cancelled("cancelled")
        if hook_exc is not None:
            self._emit(
                listener, EventKind.FAILURE, name, f"handoff hook failed: {type(hook_exc).__name__}"
            )

    async def _handle_failure(
        self,
        backend: Backend,
        exc: BackendError,
        cancel: CancelToken,
        listener: EventListener | None,
    ) -> None:
        """Bookkeeping for a failed backend. Does not decide whether to continue."""
        name = backend.name
        now = self._clock()
        self.usage.record_error(name, f"{type(exc).__name__}: {exc}")
        if isinstance(exc, LimitError):
            until, source = self._limit_until(exc, now)
            self._cooldowns.set_cooldown(name, until, "usage limit reached", source)
            self._cooldowns.record_failure(name, now, "limit")
            self._emit(
                listener, EventKind.LIMIT, name, f"usage limit; cooldown until {_hhmm(until)}"
            )
            await self._run_handoff(name, cancel, listener)
        elif isinstance(exc, AuthError):
            self._disabled[name] = "auth"
            hint = exc.fix_hint or "check credentials"
            self._emit(listener, EventKind.AUTH, name, f"authentication failed; {hint}")
        elif isinstance(exc, BackendConfigError):
            self._disabled[name] = "config"
            self._emit(listener, EventKind.CONFIG, name, f"misconfigured: {exc}")
        else:
            kind = "transient" if isinstance(exc, TransientError) else "error"
            self._cooldowns.record_failure(name, now, kind)
            self._emit(listener, EventKind.FAILURE, name, f"{kind}: {exc}")

    # -- public API ----------------------------------------------------
    async def run_task(
        self,
        task: str,
        context: Context,
        cancel: CancelToken,
        on_chunk: ChunkCallback | None = None,
        *,
        forced_backend: str | None = None,
        on_event: EventListener | None = None,
    ) -> Result:
        forced = forced_backend
        tried: set[str] = set()
        previous: str | None = None
        while True:
            if cancel.cancelled:
                raise Cancelled("cancelled")
            candidates, reasons = self._candidates(context.task_type, tried, on_event)
            if forced is not None:
                candidates = [b for b in candidates if b.name == forced]
                if not candidates:
                    if forced not in self._registry.names():
                        reasons[forced] = "unknown backend"
                    raise self._exhausted_forced(forced, reasons.get(forced, "unknown"), on_event)
            if not candidates:
                raise self._exhausted(reasons, on_event)
            backend = candidates[0]
            if previous is not None:
                self._emit(on_event, EventKind.SWITCH, backend.name, f"switching from {previous}")
            self._emit(on_event, EventKind.START, backend.name, context.task_type.value)
            failure: BackendError | None = None
            was_cancelled = False
            result: Result | None = None
            try:
                result = await self._run_with_retries(
                    backend, task, context, cancel, on_chunk, on_event
                )
            except Cancelled:
                was_cancelled = True
            except BackendError as exc:
                failure = exc
            # Raise outside the except blocks so no raw backend text is chained as context.
            if was_cancelled:
                raise Cancelled("cancelled") from None
            if failure is not None:
                await self._handle_failure(backend, failure, cancel, on_event)
                if forced is not None:
                    raise _clean(failure) from None
                tried.add(backend.name)
                previous = backend.name
                continue
            if result is None:  # pragma: no cover - loop invariant
                raise BackendError("internal router error: no result", backend=backend.name)
            self.usage.record(backend.name, result.usage)
            return result

    def _exhausted_forced(
        self, forced: str, reason: str, listener: EventListener | None
    ) -> NoBackendAvailable:
        earliest = self._cooldowns.earliest_reset([forced], self._clock())
        msg = _redact(f"Backend {forced} not usable ({reason})")
        self._emit(listener, EventKind.EXHAUSTED, forced, msg)
        return NoBackendAvailable(msg, earliest_reset=earliest)
