"""Handoff hook execution: bounded by a timeout, races cancel, never fatal."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from swapai.backends.base import CancelToken
from swapai.core.errors import Cancelled


async def run_handoff(
    hook_fn: Callable[[str, str], Awaitable[None]],
    name: str,
    reason: str,
    cancel: CancelToken,
    report: Callable[[str], None],
    timeout: float,
) -> None:
    hook = asyncio.ensure_future(hook_fn(name, reason))
    waiter = asyncio.ensure_future(cancel.wait())
    try:
        await asyncio.wait({hook, waiter}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for t in (hook, waiter):
            if not t.done():
                t.cancel()
        await asyncio.gather(hook, waiter, return_exceptions=True)
    if cancel.cancelled:
        raise Cancelled("cancelled")
    if hook.cancelled():
        report("handoff hook timed out")
        return
    hook_exc = hook.exception()
    if isinstance(hook_exc, Cancelled):
        raise Cancelled("cancelled")
    if hook_exc is not None:
        report(f"handoff hook failed: {type(hook_exc).__name__}")
