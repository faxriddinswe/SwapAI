"""Deterministic fakes for router tests."""

from __future__ import annotations

from collections.abc import Callable

from swapai.backends.base import (
    Backend,
    BackendKind,
    CancelToken,
    Capabilities,
    ChunkCallback,
    Context,
    Health,
    HealthState,
    Result,
    Usage,
)
from swapai.core.errors import Cancelled


class WaitForCancel:
    """Script step: block until the cancel token fires, then raise Cancelled."""


WAIT_FOR_CANCEL = WaitForCancel()

ScriptItem = str | BaseException | WaitForCancel | Callable[[], str]


class FakeClock:
    def __init__(self, now: float = 1_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeBackend:
    def __init__(
        self,
        name: str,
        kind: BackendKind = BackendKind.API,
        capabilities: Capabilities | None = None,
        script: list[ScriptItem] | None = None,
        available: bool = True,
    ) -> None:
        self.name = name
        self.kind = kind
        self.capabilities = capabilities or Capabilities()
        self.script: list[ScriptItem] = script if script is not None else ["ok"]
        self.available = available
        self.calls = 0

    def is_available(self) -> bool:
        return self.available

    def health(self) -> Health:
        return Health(HealthState.READY if self.available else HealthState.DISABLED)

    async def run(
        self,
        task: str,
        context: Context,
        cancel: CancelToken,
        on_chunk: ChunkCallback | None = None,
    ) -> Result:
        index = min(self.calls, len(self.script) - 1) if self.script else -1
        self.calls += 1
        item: ScriptItem = self.script[index] if index >= 0 else "ok"
        if isinstance(item, WaitForCancel):
            await cancel.wait()
            raise Cancelled("cancelled")
        if callable(item):
            item = item()
        if isinstance(item, BaseException):
            raise item
        if on_chunk is not None:
            for word in item.split(" "):
                on_chunk(word)
        usage = Usage(1, len(task.split()), len(item.split()), True)
        return Result(text=item, backend=self.name, usage=usage)


def _check() -> Backend:
    return FakeBackend("x")
