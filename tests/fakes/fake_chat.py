"""Scripted ChatClient and Tool fakes for agent-loop tests."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from swapai.backends.api.chat import Completion, ToolCall
from swapai.backends.base import CancelToken
from swapai.tools.base import ToolContext, ToolResult, ToolSpec


class WaitForever:
    """Script step: block until cancelled (the loop must cancel us)."""


WAIT_FOREVER = WaitForever()
Step = Completion | BaseException | WaitForever


class FakeChatClient:
    def __init__(self, script: Sequence[Step]) -> None:
        self.script = list(script)
        self.calls: list[list[dict[str, Any]]] = []
        self.tool_schemas: list[list[dict[str, Any]]] = []

    async def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        cancel: CancelToken,
        on_chunk: Callable[[str], None] | None = None,
    ) -> Completion:
        self.calls.append([dict(m) for m in messages])
        self.tool_schemas.append(tools)
        step = self.script.pop(0)
        if isinstance(step, WaitForever):
            await asyncio.Event().wait()
            raise AssertionError("unreachable")
        if isinstance(step, BaseException):
            raise step
        if on_chunk and step.text:
            on_chunk(step.text)
        return step


@dataclass(frozen=True)
class RawCompletion(Completion):
    raw_message: dict[str, Any] | None = None


def call(name: str, arguments: str = "{}", id: str = "c1") -> ToolCall:
    return ToolCall(id=id, name=name, arguments=arguments)


class FakeTool:
    def __init__(
        self,
        name: str = "echo",
        result: str | ToolResult = "ok",
        raises: BaseException | None = None,
        block: bool = False,
        mutating: bool = False,
    ) -> None:
        self.spec = ToolSpec(
            name, f"fake {name}", {"type": "object", "properties": {}}, mutating=mutating
        )
        self._result = result
        self._raises = raises
        self._block = block
        self.calls: list[dict[str, Any]] = []
        self.ctxs: list[ToolContext] = []

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        self.calls.append(args)
        self.ctxs.append(ctx)
        if self._block:
            await asyncio.Event().wait()
        if self._raises is not None:
            raise self._raises
        if isinstance(self._result, ToolResult):
            return self._result
        return ToolResult(self._result)
